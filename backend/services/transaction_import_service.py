import csv
import hashlib
import io
import logging
import re
from datetime import datetime

from sqlalchemy.orm import Session

from backend.configurations.bank_config import (
    BANK_MAPPINGS,
    CATEGORY_RULES,
    DEFAULT_CATEGORY_ID,
    INCOME_SOURCE_RULES,
    DEFAULT_INCOME_SOURCE_ID,
    CREDIT_OVERRIDE_KEYWORDS,
    INVESTMENT_DEFAULTS,
    INVESTMENT_OVERRIDE_KEYWORDS,
    INVESTMENT_RULES,
)
from backend.schemas.expense_schema import ExpenseCreate
from backend.schemas.income_schema import IncomeCreate
from backend.schemas.investments.common import InvestmentBase
from backend.schemas.investments.mutual_fund_schema import MutualFundInvestmentCreate
from backend.schemas.investments.stock_schema import StockInvestmentCreate
from backend.services.expense_services import create_expense
from backend.services.income_services import create_income
from backend.services.investments.mutual_fund import create_mutual_fund
from backend.services.investments.stock import create_stock
from backend.summarizing import update_mutual_fund_summary, update_stock_summary
from utilities.common.app_config import config

logger = config.setup_logger("backend.services.transaction_import")


def normalize_headers(decoded_file: str, delimiter: str):
    """
    Normalize empty/duplicate headers and return headers + data lines.
    """
    lines = decoded_file.splitlines()
    header_line = lines[0]

    raw_headers = next(csv.reader([header_line], delimiter=delimiter))

    headers = []
    seen = {}
    extra_index = 1

    for h in raw_headers:
        name = h.strip()

        if not name:
            name = f"__extra_{extra_index}"
            extra_index += 1

        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1

        headers.append(name)

    # Return headers + remaining CSV content (WITHOUT header line)
    remaining_csv = "\n".join(lines[1:])
    return headers, remaining_csv


def parse_date(date_str: str, fmt: str) -> datetime:
    try:
        return datetime.strptime(date_str, fmt)
    except ValueError:
        # Fallback for common variations if needed
        return datetime.now()


def extract_extra_columns(row: dict) -> str:
    """
    Collects values from generated __extra_* columns.
    """
    extras = [
        v.strip()
        for k, v in row.items()
        if k.startswith("__extra_") and v and v.strip()
    ]
    return " ".join(extras)


def build_full_description(row: dict, primary_desc_col: str | None) -> str:
    """
    Builds a single searchable description string from:
    - main description column
    - all __extra_* columns
    """
    parts = []

    if primary_desc_col:
        main_desc = row.get(primary_desc_col)
        if main_desc:
            parts.append(main_desc.strip())

    for key, value in row.items():
        if (
                (key.startswith("__extra_") | key.startswith("Benefeciary"))
                and value
                and value.strip()
        ):
            parts.append(value.strip())

    return " | ".join(parts)


def determine_category(description: str) -> int:
    description = description.lower()
    print(f"\n[DEBUG] Categorizing: '{description}'")
    for cat_id, keywords in CATEGORY_RULES.items():
        for keyword in keywords:
            if keyword.lower() in description:
                print(f"[DEBUG]   Matched keyword '{keyword}' -> Category ID {cat_id}")
                return cat_id
    print(f"[DEBUG]   No match found. Using Default Category ID {DEFAULT_CATEGORY_ID}")
    return DEFAULT_CATEGORY_ID


def determine_income_source(description: str) -> int:
    description = description.lower()
    print(f"\n[DEBUG] Determining Income Source: '{description}'")
    for source_id, keywords in INCOME_SOURCE_RULES.items():
        for keyword in keywords:
            if keyword.lower() in description:
                print(f"[DEBUG]   Matched keyword '{keyword}' -> Source ID {source_id}")
                return source_id
    print(
        f"[DEBUG]   No match found. Using Default Source ID {DEFAULT_INCOME_SOURCE_ID}"
    )
    return DEFAULT_INCOME_SOURCE_ID


def decode_file(file_content: bytes) -> str:
    """Attempt to decode bytes using common encodings."""
    encodings = ["utf-8", "windows-1250", "iso-8859-2", "cp1252", "latin1"]
    for enc in encodings:
        try:
            return file_content.decode(enc)
        except UnicodeDecodeError:
            continue
    # If all fail, try utf-8 with replacement to at least not crash, though data might be ugly
    logger.warning("All encodings failed. Falling back to utf-8 with replacement.")
    return file_content.decode("utf-8", errors="replace")


def parse_date_strict(date_str: str, fmt: str) -> datetime:
    """Parse a statement date; unlike parse_date(), never invent today's date."""
    cleaned = (date_str or "").strip()
    if not cleaned:
        raise ValueError("Missing transaction date")
    return datetime.strptime(cleaned, fmt)


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).lower()


def transaction_fingerprint(
    bank: str, txn_date: str, description: str, amount: float,
    is_credit: bool, reference: str = "",
) -> str:
    """Stable key used to reject duplicate imports of the same statement row."""
    raw = "|".join(
        [
            bank.lower(),
            txn_date,
            f"{abs(float(amount)):.2f}",
            "C" if is_credit else "D",
            normalize_text(description)[:120],
            normalize_text(reference)[:60],
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def classify_transaction(description: str, is_credit: bool):
    """Propose a row kind and, for investments, an investment category id."""
    text = normalize_text(description)
    if any(keyword in text for keyword in CREDIT_OVERRIDE_KEYWORDS):
        return "income", None

    def investment_type():
        for type_id, keywords in INVESTMENT_RULES.items():
            if any(keyword in text for keyword in keywords):
                return type_id
        return None

    # A few exports place a genuine investment debit in the CR column.
    if any(keyword in text for keyword in INVESTMENT_OVERRIDE_KEYWORDS):
        return "investment", investment_type() or 5
    if not is_credit:
        type_id = investment_type()
        if type_id is not None:
            return "investment", type_id
    return ("income", None) if is_credit else ("expense", None)


def find_header_and_rows(decoded_file: str, delimiter: str, mapping: dict):
    """Skip bank preambles/footers and return the real header plus data lines.

    Poland-origin statements (IPKO, Alior, Millennium, Revolut) start with the
    header on line 1. Axis puts a 19-line address block before the real header
    and a long disclaimer after the last transaction.
    """
    lines = decoded_file.splitlines()
    start = 0
    markers = mapping.get("header_markers") or []
    if markers:
        for index, line in enumerate(lines):
            if all(marker.lower() in line.lower() for marker in markers):
                start = index
                break
        else:
            raise ValueError(
                "Could not find the statement header. Expected columns: "
                + ", ".join(markers)
            )

    header_line = lines[start]
    raw_headers = next(csv.reader([header_line], delimiter=delimiter))
    headers = []
    seen = {}
    extra_index = 1
    for raw in raw_headers:
        name = raw.strip()
        if not name:
            name = f"__extra_{extra_index}"
            extra_index += 1
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        headers.append(name)

    data_lines = []
    footers = [marker.lower() for marker in mapping.get("footer_markers", [])]
    for line in lines[start + 1:]:
        if any(marker in line.lower() for marker in footers):
            break
        data_lines.append(line)
    return headers, "\n".join(data_lines)


def build_preview_row(
    bank: str,
    txn_date: datetime,
    description: str,
    amount: float,
    is_credit: bool,
    currency: str,
    reference: str = "",
) -> dict:
    kind, investment_type_id = classify_transaction(description, is_credit)
    row = {
        "date": txn_date.strftime("%Y-%m-%d"),
        "description": normalize_text(description),
        "amount": abs(float(amount)),
        "currency": currency,
        "type": "income" if is_credit else "expense",
        "kind": kind,
        "category_id": None if is_credit else determine_category(description),
        "source_id": determine_income_source(description) if is_credit else None,
        "reference": reference,
        "fingerprint": transaction_fingerprint(
            bank, txn_date.strftime("%Y-%m-%d"), description, amount,
            is_credit, reference
        ),
    }
    if investment_type_id is not None:
        defaults = INVESTMENT_DEFAULTS.get(investment_type_id, {})
        row.update(
            {
                "investment_type_id": defaults.get("investment_type_id"),
                "region_id": defaults.get("region_id", 1),
                "investment_kind": "stock" if investment_type_id in (2, 8) else "mutual_fund",
                "transaction_type": "BUY",
                "initial_price": None,
                "quantity": None,
                "symbol": None,
                "instrument_name": None,
            }
        )
    return row


def preview_csv_import(
        file_content: bytes,
        bank_name: str,
        currency: str = "INR",
        file_name: str = "",
) -> list[dict]:
    """
    Parses CSV or TXT and returns a list of potential transactions with proposed categories/sources.
    Does NOT save to DB.
    """
    bank_name = bank_name.lower()
    if bank_name not in BANK_MAPPINGS:
        raise ValueError(f"Bank '{bank_name}' not supported.")

    mapping = BANK_MAPPINGS[bank_name]

    # 1. Decode & Normalize
    decoded_file = decode_file(file_content)

    if file_name.lower().endswith(".txt"):
        if bank_name == "hdfc":
            return parse_hdfc_txt(decoded_file, currency)
        else:
            raise ValueError(f"TXT parsing for bank '{bank_name}' not supported.")

    first_line = decoded_file.split("\n")[0]
    delimiter = (
        ";"
        if ";" in first_line and first_line.count(";") > first_line.count(",")
        else ","
    )
    headers, remaining_csv = find_header_and_rows(decoded_file, delimiter, mapping)

    csv_reader = csv.DictReader(
        io.StringIO(remaining_csv), fieldnames=headers, delimiter=delimiter
    )

    preview_data = []

    for row in csv_reader:
        if not any(row.values()):
            continue

        try:
            # Parse Date
            date_col = mapping["date"]
            date_fmt = mapping.get("date_format")
            txn_date = parse_date_strict(row.get(date_col, ""), date_fmt)

            # Parse Description
            desc_col = mapping.get("description")
            full_description = build_full_description(row, desc_col)

            # Determine Amount & Type
            amount = 0.0
            is_credit = False

            if "debit" in mapping and "credit" in mapping:
                debit_str = row.get(mapping["debit"], "").replace(",", "").strip()
                credit_str = row.get(mapping["credit"], "").replace(",", "").strip()
                if debit_str:
                    amount = abs(float(debit_str))
                    is_credit = False
                elif credit_str:
                    amount = abs(float(credit_str))
                    is_credit = True

            elif "amount" in mapping and "type" in mapping:
                amt_str = row.get(mapping["amount"], "").replace(",", "").strip()
                type_str = row.get(mapping["type"], "").lower()
                amount = abs(float(amt_str))
                is_credit = "cr" in type_str

            elif "amount" in mapping:
                amt_str = (
                    row.get(mapping["amount"], "")
                    .replace(",", "")
                    .replace(" ", "")
                    .replace("\xa0", "")
                )
                amount = float(amt_str)
                if amount >= 0:
                    is_credit = True
                else:
                    is_credit = False
                    amount = abs(amount)

            reference = (row.get("CHQNO") or "").strip()
            if reference in ("-", ""):
                reference = ""
            preview_row = build_preview_row(
                bank_name, txn_date, full_description, amount, is_credit,
                currency, reference
            )
            preview_row["original_row"] = row
            preview_data.append(preview_row)

        except Exception as e:
            logger.error(f"Error parsing row for preview: {e}")
            continue

    return preview_data


def parse_hdfc_txt(decoded_file: str, currency: str, bank: str = "hdfc") -> list[dict]:
    """Parse HDFC's fixed-width text statements, including wrapped narration."""
    mapping = BANK_MAPPINGS.get(bank, {})
    footers = [
        marker.lower()
        for marker in mapping.get("footer_markers", ["********", "STATEMENT SUMMARY", "End Of Statement"])
    ]
    date_pattern = re.compile(r"^\d{2}/\d{2}/\d{2}\s")
    preview_data = []
    current = None

    for line in decoded_file.splitlines():
        if any(marker in line.lower() for marker in footers):
            break

        if date_pattern.match(line):
            if current:
                preview_data.append(current)
            date_str = line[0:8].strip()
            narration = line[10:52].strip()
            withdrawal = line[80:100].strip().replace(",", "")
            deposit = line[100:120].strip().replace(",", "")
            amount = 0.0
            is_credit = False
            if deposit:
                amount = abs(float(deposit))
                is_credit = True
            elif withdrawal:
                amount = abs(float(withdrawal))
            txn_date = parse_date_strict(date_str, "%d/%m/%y")
            current = {
                "_date": txn_date,
                "_narration": narration,
                "_amount": amount,
                "_credit": is_credit,
                "_ref": line[52:80].strip(),
                "_raw": line.strip(),
            }
        elif current and len(line) > 10 and line[10:52].strip():
            extra = line[10:52].strip()
            current["_narration"] += " " + extra
            current["_raw"] += " " + extra

    if current:
        preview_data.append(current)

    result = []
    for txn in preview_data:
        description = normalize_text(txn["_narration"])
        reference = txn["_ref"] if txn["_ref"] not in ("-", "") else ""
        row = build_preview_row(
            bank,
            txn["_date"],
            description,
            txn["_amount"],
            txn["_credit"],
            currency,
            reference,
        )
        row["original_row"] = {"raw_line": txn["_raw"]}
        result.append(row)
    return result


def update_category_rules_file(updates: list[dict]):
    """
    Updates bank_config.py with new rules.
    updates format: [{"id": 123, "keyword": "new_keyword", "type": "category"|"source"}]
    """
    import os

    config_path = "backend/configurations/bank_config.py"
    if not os.path.exists(config_path):
        logger.error(f"Config file not found at {config_path}")
        return

    with open(config_path, "r") as f:
        content = f.read()

    modified = False

    for update in updates:
        rule_type = update.get("type")  # 'category' or 'source'
        target_id = update.get("id")
        keyword = update.get("keyword")

        if not keyword:
            continue

        # VERY BASIC string manipulation to avoid complex AST rewriting that strips comments
        # Looking for pattern:  <id>: [ ... ]
        # We will attempt to insert the keyword into the list for that ID.

        # Determine variable name
        var_name = (
            "CATEGORY_RULES" if rule_type == "category" else "INCOME_SOURCE_RULES"
        )

        # We need to find the start of the dict, then the key.
        # This is a bit brittle but regex can help.

        # Regex to find: <id>: [ ... ]
        # We want to match:     12: [ ..., "existing" ],
        # And replace with:     12: [ ..., "existing", "new_keyword" ],

        # Regex explanation:
        # 1. Match the key (e.g. 12 or 6) followed by : and optional whitespace
        # 2. Match [
        # 3. Match content inside (lazy)
        # 4. Match ]

        # Check if we are inside the correct variable block?
        # Ideally we only search within the relevant block, but IDs are unique per dict usually

        start_idx = content.find(f"{var_name} = {{")
        if start_idx == -1:
            continue

        # Find the end of this dict (approximate, looking for next variable or file end)
        # Assuming brace matching is hard, let's limit search window?
        # Or just use the fact that the key indentation is likely 4 spaces.

        # Better approach: Read lines, state machine.
        lines = content.splitlines()
        new_lines = []
        in_target_dict = False

        for line in lines:
            if line.startswith(f"{var_name} = {{"):
                in_target_dict = True
            elif in_target_dict and line.startswith("}"):
                in_target_dict = False

            if in_target_dict:
                # Check for key match: "    6: ["
                stripped = line.strip()
                if stripped.startswith(f"{target_id}: ["):
                    # Found the line!
                    # Check if it's a single line list "12: []," or multi-line.
                    if "]" in line:
                        # Single line or end of multi-line on same line?
                        # e.g. 12: [],  -> insert inside
                        parts = line.split("]")
                        # Insert before the last ]
                        # line = '    12: ["a", "b"],'
                        # parts[0] = '    12: ["a", "b"'
                        new_line = f'{parts[0]}, "{keyword}"],{parts[1] if len(parts) > 1 else ""}'
                        # Clean up potential double commas
                        new_line = new_line.replace(",,", ",").replace("[,", "[")
                        new_lines.append(new_line)
                    else:
                        # Multi-line array start
                        new_lines.append(line)
                        # We can just append the new keyword as the first item in the list on next line
                        new_lines.append(f'        "{keyword}",')

                    modified = True
                    continue  # Skip adding the original line

            new_lines.append(line)

        content = "\n".join(new_lines)

    if modified:
        with open(config_path, "w") as f:
            f.write(content)

        # TOUCH RESTART FLAG
        with open(".restart_required", "w") as f:
            f.write("Restart required due to config update.")


def _currency_id(code: str) -> int:
    return {"INR": 1, "PLN": 2, "USD": 3}.get((code or "INR").upper(), 1)


def _already_imported(db: Session, kind: str, user_id: int, fingerprint: str | None) -> bool:
    if not fingerprint:
        return False
    from backend.models.earnings.income import Income
    from backend.models.investments.mutual_fund import MutualFundInvestment
    from backend.models.investments.stock import StockInvestment
    from backend.models.spendings.expense import Expense

    if kind == "income":
        return (
            db.query(Income)
            .filter(Income.user_id == user_id, Income.import_fingerprint == fingerprint)
            .first()
            is not None
        )
    if kind == "expense":
        return (
            db.query(Expense)
            .filter(Expense.user_id == user_id, Expense.import_fingerprint == fingerprint)
            .first()
            is not None
        )
    for model, owner in (
        (StockInvestment, StockInvestment.investor),
        (MutualFundInvestment, MutualFundInvestment.investor),
    ):
        if (
            db.query(model)
            .filter(owner == user_id, model.import_fingerprint == fingerprint)
            .first()
            is not None
        ):
            return True
    return False


def _create_investment(db: Session, user_id: int, txn: dict, t_date: datetime, bank_name: str | None = None):
    kind = (txn.get("investment_kind") or "").lower()
    symbol = (txn.get("symbol") or "").strip()
    name = (txn.get("instrument_name") or "").strip()
    price = txn.get("initial_price")
    quantity = txn.get("quantity")
    amount = abs(float(txn["amount"]))

    if kind not in ("stock", "mutual_fund"):
        raise ValueError("Choose an instrument type (stock or mutual fund)")
    if not symbol or not name:
        raise ValueError("Choose an instrument with a symbol and a name")
    if price is None or float(price) <= 0:
        raise ValueError("Enter the price per unit")
    if quantity is None or float(quantity) <= 0:
        raise ValueError("Enter the quantity")
    if amount <= 0:
        raise ValueError("Amount must be greater than zero")

    currency_id = _currency_id(txn.get("currency", "INR"))
    type_id = txn.get("investment_type_id") or (2 if kind == "stock" else 5)
    region_id = txn.get("region_id") or 1
    transaction_type = (txn.get("transaction_type") or "BUY").upper()

    if kind == "stock":
        data = StockInvestmentCreate(
            investor=user_id,
            currency_id=currency_id,
            region_id=region_id,
            investment_type_id=int(type_id),
            investment_subcategory_id=None,
            transaction_type=transaction_type,
            total_invested_amount=amount,
            investment_date=t_date,
            stock_symbol=symbol,
            stock_name=name,
            initial_price_per_stock=float(price),
            stock_quantity=float(quantity),
            dividend_paying=bool(txn.get("dividend_paying") or False),
        )
        created = create_stock(db, data)
        update_stock_summary.update(db, data)
    else:
        data = MutualFundInvestmentCreate(
            investor=user_id,
            currency_id=currency_id,
            region_id=region_id,
            investment_type_id=int(type_id),
            investment_subcategory_id=None,
            transaction_type=transaction_type,
            total_invested_amount=amount,
            investment_date=t_date,
            scheme_code=symbol,
            fund_name=name,
            initial_price_per_unit=float(price),
            unit_quantity=float(quantity),
        )
        created = create_mutual_fund(db, data)
        update_mutual_fund_summary.update(db, data)

    created.import_fingerprint = txn.get("fingerprint")
    created.source_bank = bank_name or txn.get("source_bank")
    created.source_ref = txn.get("reference")
    db.commit()
    return created


def confirm_import_and_learn(
    db: Session,
    user_id: int,
    transactions: list[dict],
    bank_name: str | None = None,
) -> dict:
    """Save valid rows and return the invalid ones for another preview pass.

    A validation failure on one row never rolls back the rows that were valid.
    """
    processed = 0
    failures = []
    updates_to_learn = []

    seen = set()
    for txn in transactions:
        row = dict(txn)
        try:
            amount = abs(float(row["amount"]))
            currency = row.get("currency", "INR")
            t_date = row["date"]
            if isinstance(t_date, str):
                t_date = datetime.strptime(t_date, "%Y-%m-%d")

            kind = (row.get("kind") or row.get("type") or "expense").lower()
            if kind not in ("income", "expense", "investment"):
                raise ValueError(f"Unknown transaction type: {kind}")

            fingerprint = row.get("fingerprint")
            if fingerprint and fingerprint in seen:
                raise ValueError("Duplicate row in this upload")
            if fingerprint:
                seen.add(fingerprint)
            if _already_imported(db, kind, user_id, fingerprint):
                raise ValueError("Already imported from this statement")

            if kind == "income":
                source_id = row.get("source_id") or DEFAULT_INCOME_SOURCE_ID
                inc = IncomeCreate(
                    user_id=user_id,
                    source_id=int(source_id),
                    amount=amount,
                    currency=currency,
                    earned_date=t_date,
                    import_fingerprint=fingerprint,
                    source_bank=bank_name,
                    source_ref=row.get("reference"),
                )
                create_income(db, inc)
                if row.get("learn_keyword"):
                    updates_to_learn.append(
                        {"type": "source", "id": int(source_id),
                         "keyword": row["learn_keyword"]}
                    )
            elif kind == "expense":
                category_id = row.get("category_id") or DEFAULT_CATEGORY_ID
                exp = ExpenseCreate(
                    user_id=user_id,
                    category_id=int(category_id),
                    amount=amount,
                    currency=currency,
                    spent_date=t_date,
                    import_fingerprint=fingerprint,
                    source_bank=bank_name,
                    source_ref=row.get("reference"),
                )
                create_expense(db, exp)
                if row.get("learn_keyword"):
                    updates_to_learn.append(
                        {"type": "category", "id": int(category_id),
                         "keyword": row["learn_keyword"]}
                    )
            else:
                _create_investment(db, user_id, row, t_date, bank_name)

            processed += 1
        except Exception as exc:
            logger.warning(f"Import row rejected: {exc}")
            failures.append({"row": row, "error": str(exc)})

    if updates_to_learn:
        update_category_rules_file(updates_to_learn)

    return {
        "status": "partial" if failures else "success",
        "processed": processed,
        "failed": failures,
        "learned": len(updates_to_learn),
    }
