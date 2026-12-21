import asyncio
import os
import pyotp
from cachetools import TTLCache
from sqlalchemy.ext.asyncio import AsyncSession
from monarchmoney import MonarchMoney
from ..models import Credentials

# Path for session persistence - logic says store in DB, but library uses file.
# We will use DB to store/retrieve the session json bytes.

_MONARCH_CLIENT_CACHE: TTLCache = TTLCache(maxsize=32, ttl=300)
_ACCOUNTS_CACHE: TTLCache = TTLCache(maxsize=32, ttl=300)
_CASHFLOW_SUMMARY_CACHE: TTLCache = TTLCache(maxsize=64, ttl=300)
_CATEGORIES_CACHE: TTLCache = TTLCache(maxsize=32, ttl=300)
_TAGS_CACHE: TTLCache = TTLCache(maxsize=32, ttl=300)

DEFAULT_MONARCH_TIMEOUT = 30


def _get_monarch_timeout() -> int:
    """Return configured Monarch API timeout in seconds, falling back to DEFAULT_MONARCH_TIMEOUT."""
    raw = os.getenv("MONARCH_API_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_MONARCH_TIMEOUT
    try:
        value = int(raw)
        return value if value > 0 else DEFAULT_MONARCH_TIMEOUT
    except ValueError:
        return DEFAULT_MONARCH_TIMEOUT


async def _get_accounts_cached(mm: MonarchMoney, force_refresh: bool = False):
    if isinstance(mm, MonarchMoney):
        key = id(mm)
        if not force_refresh and key in _ACCOUNTS_CACHE:
            return _ACCOUNTS_CACHE[key]
        res = await mm.get_accounts()
        _ACCOUNTS_CACHE[key] = res
        return res
    return await mm.get_accounts()


async def get_cashflow_summary_cached(
    mm: MonarchMoney,
    start_date: str,
    end_date: str,
    force_refresh: bool = False,
):
    if isinstance(mm, MonarchMoney):
        key = (id(mm), start_date, end_date)
        if not force_refresh and key in _CASHFLOW_SUMMARY_CACHE:
            return _CASHFLOW_SUMMARY_CACHE[key]
        res = await mm.get_cashflow_summary(start_date=start_date, end_date=end_date)
        _CASHFLOW_SUMMARY_CACHE[key] = res
        return res
    return await mm.get_cashflow_summary(start_date=start_date, end_date=end_date)


async def _get_categories_cached(mm: MonarchMoney):
    if isinstance(mm, MonarchMoney):
        key = id(mm)
        if key in _CATEGORIES_CACHE:
            return _CATEGORIES_CACHE[key]
        res = await mm.get_transaction_categories()
        _CATEGORIES_CACHE[key] = res
        return res
    return await mm.get_transaction_categories()


async def _get_tags_cached(mm: MonarchMoney):
    if isinstance(mm, MonarchMoney):
        key = id(mm)
        if key in _TAGS_CACHE:
            return _TAGS_CACHE[key]
        res = await mm.get_transaction_tags()
        _TAGS_CACHE[key] = res
        return res
    return await mm.get_transaction_tags()

async def get_latest_credentials(db: AsyncSession) -> Credentials:
    """
    Retrieve the most relevant and recently updated Credentials record for MM_EMAIL.
    """
    from sqlalchemy import select
    mm_email = (os.getenv("MM_EMAIL") or "").strip()
    if not mm_email:
        raise RuntimeError("MM_EMAIL environment variable is not set")

    stmt = (
        select(Credentials)
        .where(Credentials.email == mm_email)
        .order_by(Credentials.last_update_date.desc().nullslast(), Credentials.id.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().first()


async def get_monarch_client(db: AsyncSession, user_id: int):
    # Fetch credentials
    creds = await db.get(Credentials, user_id)
    if not creds:
        raise ValueError("No credentials found for user")

    mm = MonarchMoney(timeout=_get_monarch_timeout())

    # --- Strategy 1: Cookie-based auth (NEW — Monarch security update 2025) ---
    # Restores the cookie jar captured at login time (csrftoken + session cookie).
    # The session cookie is long-lived when trusted_device=True was used.
    if creds.monarch_cookies:
        cookie_fp = tuple(sorted(creds.monarch_cookies.items()))
        cache_key = (user_id, cookie_fp)
        cached_mm = _MONARCH_CLIENT_CACHE.get(cache_key)
        if cached_mm is not None:
            return cached_mm

        mm._cookie_jar = creds.monarch_cookies
        csrf = creds.monarch_cookies.get("csrftoken")
        if csrf:
            mm._headers["X-Csrftoken"] = csrf
        try:
            await mm.get_subscription_details()
            print("✅ Authenticated via cookie-based auth (new)")
            _MONARCH_CLIENT_CACHE[cache_key] = mm
            return mm
        except Exception as e:
            print(f"Cookie auth failed: {e}")
            mm._cookie_jar = None

    raise ValueError(
        "Monarch auth expired or missing. "
        "Run 'python scripts/cookie_login.py' to re-authenticate."
    )


async def _gql_update_one(mm: MonarchMoney, transaction_id: str, field: str, value) -> None:
    """
    Issue a single updateTransaction mutation with exactly ONE payload field besides the id.
    Monarch's API rejects mutations that combine certain fields (e.g. amount + date).
    By sending one field at a time we avoid the TransportQueryError.
    """
    from gql import gql

    query = gql(
        """
        mutation Web_TransactionDrawerUpdateTransaction($input: UpdateTransactionMutationInput!) {
            updateTransaction(input: $input) {
                transaction { id __typename }
                errors {
                    fieldErrors { field messages __typename }
                    message
                    code
                    __typename
                }
                __typename
            }
        }
        """
    )
    variables: dict = {"input": {"id": transaction_id, field: value}}
    await mm.gql_call(
        operation="Web_TransactionDrawerUpdateTransaction",
        variables=variables,
        graphql_query=query,
    )


async def update_transaction_fields(
    mm: MonarchMoney,
    transaction_id: str,
    date: str = None,
    amount: float = None,
    notes: str = None,
) -> dict:
    """
    Update one or more fields on an existing Monarch transaction by issuing a
    separate API call per field.  Returns a dict with keys for every field
    that was successfully updated and an 'amount_updated' boolean.
    """
    result: dict = {"amount_updated": False}

    if date:
        await _gql_update_one(mm, transaction_id, "date", date)
        result["date"] = date

    if notes is not None:
        await _gql_update_one(mm, transaction_id, "notes", notes)
        result["notes"] = notes

    if amount is not None:
        try:
            await _gql_update_one(mm, transaction_id, "amount", amount)
            result["amount_updated"] = True
            result["amount"] = amount
        except Exception as e:
            # Monarch may reject amount updates on some transaction types.
            # We still succeed on date + notes; just log the failure.
            print(f"⚠️  Could not update amount for {transaction_id}: {e}")

    return result

async def push_transaction(mm: MonarchMoney, data: dict):

    # data: date, amount, currency, merchant
    # Fetch accounts and categories concurrently (with 5-min TTL cache on real MonarchMoney instances)
    accounts, categories_res = await asyncio.gather(
        _get_accounts_cached(mm),
        _get_categories_cached(mm),
        return_exceptions=True,
    )
    if isinstance(accounts, Exception):
        raise accounts
    # Logic to pick account
    target_account = None
    is_cash = bool(data.get("is_cash", False))

    if is_cash:
        currency = data.get("original_currency") or data.get("currency")
        env_var = "MM_ACCOUNT_CASH_USD" if currency == "USD" else "MM_ACCOUNT_CASH_EUR"
        cash_account_id = os.environ.get(env_var)
        if not cash_account_id:
            raise ValueError(f"Transaction is marked as cash, but {env_var} environment variable is not set.")

        target_account = next((acc for acc in accounts.get('accounts', []) if str(acc.get('id')) == str(cash_account_id)), None)

        if not target_account:
            raise ValueError(f"No account found with ID '{cash_account_id}' for cash transaction ({env_var}).")
    else:
        target_name = (os.environ.get("MM_ACCOUNT") or "").strip()
        if not target_name:
            raise ValueError("MM_ACCOUNT environment variable is not set")

        target_account = next((acc for acc in accounts.get('accounts', []) if acc.get('displayName') == target_name), None)

        if not target_account:
            raise ValueError(f"No account found with name '{target_name}'. Please create a new Manual account in Monarch named '{target_name}'.")

    acc_name = target_account.get('displayName') if target_account else None
    if is_cash:
        data['account_name'] = acc_name or 'Cash On Hand'
    else:
        data['account_name'] = acc_name or target_name

    # Determine amount sign: positive for credits, negative for expenses/debits
    parsed_amount = float(data['amount'])
    is_credit = data.get('is_credit', False)
    amount = abs(parsed_amount) if is_credit else -abs(parsed_amount)
    
    # Check for original currency conversion data
    if "original_amount" in data:
        notes = (
            f"Original Price: {data['original_currency']} {data['original_amount']:.2f}\n"
            f"Exchange Rate: {data.get('exchange_rate', '?')} USD/{data['original_currency']}"
        )
    elif data['currency'] != 'USD':
        # Apply notes for non-USD that wasn't converted
        notes = f"Original Price: {data['currency']} {abs(amount):.2f}"
    else:
        # User requested redundancy for USD
        notes = f"Original Price: {data['currency']} {abs(amount):.2f}"

    user_notes = data.get("notes")
    if user_notes and user_notes.strip():
        notes = f"{notes}\n{user_notes.strip()}"

    # Fetch categories to find a valid category_id (required by API)
    category_id = None
    target_category_name = data.get('category_name')
    fallback_category_id = data.get('category_id')

    try:
        if isinstance(categories_res, Exception):
            raise categories_res
        categories_data = categories_res
        categories = categories_data.get('categories', [])
        
        target_name_lower = target_category_name.lower() if target_category_name else None
        
        cat_match = None
        matched_by_id = None
        uncategorized = None
        
        # Single pass over categories to find all potential matches
        for cat in categories:
            cat_name = cat['name']

            # Priority 1: Try to match by Name if provided
            if target_name_lower and cat_name.lower() == target_name_lower:
                cat_match = cat
                break

            # Priority 2: Keep track of ID match
            if not matched_by_id and fallback_category_id and cat['id'] == fallback_category_id:
                matched_by_id = cat

            # Priority 3: Keep track of "Uncategorized"
            if not uncategorized and cat_name == 'Uncategorized':
                uncategorized = cat

        # Resolve category_id and data updates based on priorities
        if cat_match:
            category_id = cat_match['id']
            data['category_name'] = cat_match['name'] # Update with official name (case)
            print(f"Mapped category name '{target_category_name}' to ID '{category_id}'")
        else:
            if target_category_name:
                print(f"Warning: Category name '{target_category_name}' not found in Monarch.")

            if fallback_category_id:
                category_id = fallback_category_id
                if matched_by_id:
                    data['category_name'] = matched_by_id['name']
            elif uncategorized:
                category_id = uncategorized['id']
                data['category_name'] = uncategorized['name']
            elif categories:
                category_id = categories[0]['id']
                data['category_name'] = categories[0]['name']
                print(f"Warning: 'Uncategorized' and provided mapping not found. Using fallback: {categories[0]['name']}")

    except Exception as e:
        print(f"Failed to fetch/resolve categories: {e}")
        # If we have a hard ID from mapping, we might still try to use it even if fetch failed?
        if fallback_category_id:
             category_id = fallback_category_id
             # We can't know the name if fetch failed, unless we trust what was passed (if any)
             if not data.get('category_name'):
                 data['category_name'] = "Unknown"

    if not category_id:
         raise ValueError("Could not determine a valid category_id for the transaction.")

    # Monarch API `create_transaction` date format? YYYY-MM-DD
    # LOG PAYLOAD
    payload_log = {
        "date": data['date'],
        "account_id": target_account['id'],
        "amount": amount,
        "merchant_name": data['merchant'],
        "notes": notes,
        "category_id": category_id
    }
    print(f"\n\n--- MONARCH PUSH PAYLOAD ---\n{payload_log}\n----------------------------\n")

    result = await mm.create_transaction(
        date=data['date'],
        account_id=target_account['id'],
        amount=amount, # In account currency (assuming manual is USD/EUR?)
        merchant_name=data['merchant'],
        notes=notes,
        category_id=category_id,
        update_balance=True
    )
    
    # Mark as Needs Review
    # create_transaction doesn't support this flag, so we update it immediately after.
    try:
        tx_id = result['createTransaction']['transaction']['id']
        _, existing_tags = await asyncio.gather(
            mm.update_transaction(transaction_id=tx_id, needs_review=True),
            _get_tags_cached(mm),
        )
        print(f"Marked transaction {tx_id} as 'Needs Review'")
        
        # Apply Tags
        tags_to_apply = []
        
        # Base Tag
        base_tag_name = "Imported by MM Bridge"
        base_tag_color = "#2196F3" # Material Blue
        base_tag_id = None
        
        # Cash Tag
        cash_tag_name = "Cash"
        cash_tag_color = "#4CAF50" # Material Green
        cash_tag_id = None
        apply_cash_tag = data.get('is_cash')
        
        # 1. Find existing tags
        for tag in existing_tags.get("householdTransactionTags", []):
            if tag["name"] == base_tag_name:
                base_tag_id = tag["id"]
                print(f"Found existing tag: {base_tag_name} with ID: {base_tag_id}")
            if apply_cash_tag and tag["name"] == cash_tag_name:
                cash_tag_id = tag["id"]
                print(f"Found existing tag: {cash_tag_name} with ID: {cash_tag_id}")
                
        # 2. Create missing tags
        if not base_tag_id:
            new_tag_res = await mm.create_transaction_tag(name=base_tag_name, color=base_tag_color)
            base_tag_id = new_tag_res["createTransactionTag"]["tag"]["id"]
            if isinstance(mm, MonarchMoney):
                _TAGS_CACHE.pop(id(mm), None)
            print(f"Created new tag: {base_tag_name} with ID: {base_tag_id}")
            
        if apply_cash_tag and not cash_tag_id:
            new_tag_res = await mm.create_transaction_tag(name=cash_tag_name, color=cash_tag_color)
            cash_tag_id = new_tag_res["createTransactionTag"]["tag"]["id"]
            if isinstance(mm, MonarchMoney):
                _TAGS_CACHE.pop(id(mm), None)
            print(f"Created new tag: {cash_tag_name} with ID: {cash_tag_id}")
            
        if base_tag_id:
            tags_to_apply.append(base_tag_id)
        if cash_tag_id:
            tags_to_apply.append(cash_tag_id)
            
        # 3. Apply tags
        if tags_to_apply:
            await mm.set_transaction_tags(transaction_id=tx_id, tag_ids=tags_to_apply)
            print(f"Tagged transaction {tx_id} with {len(tags_to_apply)} tags")
        
        return tx_id
            
    except Exception as e:
        print(f"Failed to apply post-creation updates (Needs Review / Tags): {e}")
        # If we created the transaction but failed updates, we should still return the ID if we have it
        if 'tx_id' in locals():
            return tx_id
