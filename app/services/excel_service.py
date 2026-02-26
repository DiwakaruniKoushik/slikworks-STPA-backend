# app/services/excel_service.py

"""
Excel Service for LHC Import
Handles parsing of Excel files with Losses, Hazards, and Constraints data.
"""

import pandas as pd
from io import BytesIO
from typing import Dict, List, Optional, Tuple, Any
from pydantic import BaseModel
import logging

logger = logging.getLogger(__name__)

class LHCImportData(BaseModel):
    losses: List[Dict[str, Any]] = []
    hazards: List[Dict[str, Any]] = []
    constraints: List[Dict[str, Any]] = []
    guidewords: List[Dict[str, Any]] = []

class ExcelParseResult(BaseModel):
    data: LHCImportData
    errors: List[str] = []
    warnings: List[str] = []

class ExcelService:
    """Service for parsing LHC Excel files"""

    EXPECTED_SHEETS = ["Losses", "Hazards", "Constraints", "Guidewords"]
    REQUIRED_COLUMNS = ["Name"]

    @staticmethod
    def parse_excel_file(file_content: bytes) -> ExcelParseResult:
        """
        Parse Excel file and extract LHC data

        Args:
            file_content: Raw Excel file bytes

        Returns:
            ExcelParseResult with parsed data and any errors/warnings
        """
        errors = []
        warnings = []
        data = LHCImportData()

        try:
            # Read Excel file
            excel_data = pd.read_excel(
                BytesIO(file_content), sheet_name=None, engine="openpyxl"
            )

            # Check for expected sheets
            available_sheets = list(excel_data.keys())

            for sheet_name in ExcelService.EXPECTED_SHEETS:
                if sheet_name not in available_sheets:
                    warnings.append(f"Sheet '{sheet_name}' not found, skipping")
                    continue

                # Parse each sheet
                sheet_data = excel_data[sheet_name]
                if sheet_name == "Losses":
                    result = ExcelService._parse_sheet(sheet_data, "Losses")
                    data.losses = result["items"]
                    errors.extend(result["errors"])
                    warnings.extend(result["warnings"])
                elif sheet_name == "Hazards":
                    result = ExcelService._parse_sheet(sheet_data, "Hazards")
                    data.hazards = result["items"]
                    errors.extend(result["errors"])
                    warnings.extend(result["warnings"])
                elif sheet_name == "Constraints":
                    result = ExcelService._parse_sheet(sheet_data, "Constraints")
                    data.constraints = result["items"]
                    errors.extend(result["errors"])
                    warnings.extend(result["warnings"])
                elif sheet_name == "Guidewords":
                    result = ExcelService._parse_sheet(sheet_data, "Guidewords")
                    data.guidewords = result["items"]
                    errors.extend(result["errors"])
                    warnings.extend(result["warnings"])

        except Exception as e:
            errors.append(f"Failed to parse Excel file: {str(e)}")
            logger.error(f"Excel parsing error: {str(e)}")

        return ExcelParseResult(data=data, errors=errors, warnings=warnings)

    @staticmethod
    def _parse_sheet(df: pd.DataFrame, sheet_type: str) -> Dict[str, Any]:
        """
        Parse a single sheet and return items, errors, warnings

        Args:
            df: Pandas DataFrame for the sheet
            sheet_type: Type of data (Losses, Hazards, Constraints)

        Returns:
            Dict with items, errors, warnings
        """
        errors = []
        warnings = []
        items = []

        # Check if sheet is empty
        if df.empty:
            warnings.append(f"{sheet_type} sheet is empty, skipping")
            return {"items": items, "errors": errors, "warnings": warnings}

        # Clean column names (handle case variations)
        df.columns = df.columns.str.strip()

        # Check for required columns (case insensitive)
        name_col = None
        desc_col = None

        for col in df.columns:
            if col.lower() == "name":
                name_col = col
            elif col.lower().startswith("description"):
                desc_col = col

        if not name_col:
            errors.append(f"{sheet_type} sheet missing required 'Name' column")
            return {"items": items, "errors": errors, "warnings": warnings}

        # Process each row
        for idx, row in df.iterrows():
            row_num = idx + 2  # Excel rows start at 1, plus header

            # Skip empty rows (no name)
            name_value = row.get(name_col, "").strip() if pd.notna(row.get(name_col)) else ""
            if not name_value:
                continue  # Skip empty rows silently

            # Guidewords are name-only; ignore description columns for that sheet.
            desc_value = ""
            if sheet_type != "Guidewords" and desc_col and pd.notna(row.get(desc_col)):
                desc_value = str(row.get(desc_col)).strip()

            # Validate name length
            if len(name_value) > 255:
                errors.append(f"{sheet_type} row {row_num}: Name too long (max 255 characters)")
                continue

            if sheet_type != "Guidewords":
                # Validate description length
                if len(desc_value) > 1000:
                    errors.append(f"{sheet_type} row {row_num}: Description too long (max 1000 characters)")
                    continue
                item = {
                    "name": name_value,
                    "description": desc_value
                }
            else:
                item = {
                    "name": name_value
                }
            items.append(item)

        if not items:
            warnings.append(f"{sheet_type} sheet has no valid data rows")

        return {"items": items, "errors": errors, "warnings": warnings}

    @staticmethod
    def validate_import_data(data: LHCImportData, existing_names: Dict[str, List[str]]) -> Tuple[List[str], List[str]]:
        """
        Validate import data against existing data for conflicts

        Args:
            data: LHCImportData to validate
            existing_names: Dict with keys 'losses', 'hazards', 'constraints' containing lists of existing names

        Returns:
            Tuple of (errors, warnings)
        """
        errors = []
        warnings = []

        # Check for duplicates within import
        for item_type, items in [
            ("Losses", data.losses),
            ("Hazards", data.hazards),
            ("Constraints", data.constraints),
            ("Guidewords", data.guidewords),
        ]:
            names = [item["name"] for item in items]
            duplicates = set([name for name in names if names.count(name) > 1])
            for dup in duplicates:
                errors.append(f"{item_type}: Duplicate name '{dup}' found in import data")

        # Check for conflicts with existing data
        for item_type, items in [
            ("Losses", data.losses),
            ("Hazards", data.hazards),
            ("Constraints", data.constraints),
            ("Guidewords", data.guidewords),
        ]:
            existing = existing_names.get(item_type.lower() + "s", [])
            for item in items:
                if item["name"] in existing:
                    warnings.append(f"{item_type}: '{item['name']}' already exists, will be skipped")

        return errors, warnings