from fastapi import APIRouter, UploadFile, File, Form, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.configurations.bank_config import BANK_MAPPINGS
from backend.schemas.import_schema import ImportConfirmRequest, ImportConfirmResponse
from backend.services.auth import get_data_scope
from backend.services.db_services import get_db
from backend.services.transaction_import_service import (
    preview_csv_import,
    confirm_import_and_learn,
)

router = APIRouter(prefix="/import", tags=["Import"])


@router.get("/banks")
def get_supported_banks():
    return list(BANK_MAPPINGS.keys())


@router.post("/preview")
async def preview_transactions(
        bank_name: str = Form(...), currency: str = Form(...), file: UploadFile = File(...)
):
    suffix = (file.filename or "").lower()
    if not (suffix.endswith(".csv") or suffix.endswith(".txt")):
        raise HTTPException(
            status_code=400, detail="Invalid file type. Please upload a CSV or TXT file."
        )

    content = await file.read()
    try:
        # Returns List[Dict]
        result = preview_csv_import(content, bank_name, currency, file.filename)
        return result
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"An error occurred during preview: {str(e)}"
        )


@router.post("/confirm", response_model=ImportConfirmResponse)
async def confirm_transactions(
        data: ImportConfirmRequest, db: Session = Depends(get_db), scope: list[int] = Depends(get_data_scope)
):
    data.user_id = scope[0] if scope else data.user_id
    try:
        # data.transactions is List[TransactionPreview] (Pydantic models)
        # Convert to list of dicts for service
        txns_dict = [t.dict() for t in data.transactions]

        result = confirm_import_and_learn(db, data.user_id, txns_dict, data.bank_name)
        return result
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"An error occurred during confirmation: {str(e)}"
        )
