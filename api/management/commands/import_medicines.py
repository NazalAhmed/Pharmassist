import re
from pathlib import Path

import pandas as pd
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from api.models import Medicine, AlternativeMedicine


def clean_cell(value):
    if pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def norm_header(value):
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


# A list number such as "1." or "2)" -- only when it starts the entry
# (start of text, or after whitespace) and is followed by a LETTER.
# This keeps strengths like "2.5 mg" and "75/10." intact.
_LIST_NUMBER = re.compile(r"(?:^|(?<=\s))\d{1,2}\s*[.)]\s*(?=[A-Za-z])")


def split_substitutes(value):
    value = clean_cell(value)
    if not value:
        return []
    # Handles numbered entries, commas, semicolons and line breaks.
    value = _LIST_NUMBER.sub("|", value)
    parts = re.split(r"[|,;\n]+", value)
    return [p.strip(" .-") for p in parts if p.strip(" .-")]


def parse_generic_and_strength(generic):
    strength_matches = re.findall(
        r"\d+(?:\.\d+)?\s*(?:mg|mcg|g|gm|ml|iu|units?|%)"
        r"(?:\s*/\s*\d+(?:\.\d+)?\s*(?:mg|mcg|g|gm|ml|iu))?",
        generic, flags=re.I
    )
    return " + ".join(strength_matches)


class Command(BaseCommand):
    help = "Import medicine brands and alternatives from either supplied Excel format."

    def add_arguments(self, parser):
        parser.add_argument("excel_files", nargs="+", help="One or more .xlsx files")

    def handle(self, *args, **options):
        created_count = updated_count = alt_count = skipped_count = 0

        for file_name in options["excel_files"]:
            path = Path(file_name)
            if not path.exists():
                raise CommandError(f"File not found: {path}")

            try:
                workbook = pd.ExcelFile(path)
            except Exception as exc:
                raise CommandError(f"Cannot open {path}: {exc}")

            for sheet in workbook.sheet_names:
                df = pd.read_excel(path, sheet_name=sheet, header=None)
                if df.empty:
                    continue

                header_row = None
                headers = None
                for idx in range(min(10, len(df))):
                    candidate = [norm_header(v) if pd.notna(v) else "" for v in df.iloc[idx]]
                    if "brandname" in candidate:
                        header_row, headers = idx, candidate
                        break
                if header_row is None:
                    continue

                data = df.iloc[header_row + 1:].copy()
                data.columns = headers
                col = {name: name for name in headers if name}

                brand_col = col.get("brandname")
                generic_col = (
                    col.get("genericname") or col.get("genericnamewithdose")
                    or col.get("genericnameanddose")
                )
                form_col = col.get("dosageform")
                availability_col = col.get("availability")
                substitutes_col = (
                    col.get("substitutes") or col.get("substitutes23")
                    or col.get("substitute")
                )
                if not brand_col:
                    continue

                current = None
                with transaction.atomic():
                    for _, row in data.iterrows():
                        brand = clean_cell(row.get(brand_col, ""))
                        generic = clean_cell(row.get(generic_col, "")) if generic_col else ""
                        form = clean_cell(row.get(form_col, "")) if form_col else ""
                        availability = clean_cell(row.get(availability_col, "")).upper() if availability_col else ""
                        substitutes = clean_cell(row.get(substitutes_col, "")) if substitutes_col else ""

                        if brand:
                            current = Medicine.objects.filter(
                                medicine_name__iexact=brand
                            ).first()
                            if current:
                                current.generic_name = generic or current.generic_name
                                current.strength = parse_generic_and_strength(generic) or current.strength
                                current.dosage_form = form or current.dosage_form
                                if availability in ("YES", "NO"):
                                    current.available = availability == "YES"
                                current.save()
                                updated_count += 1
                            else:
                                current = Medicine.objects.create(
                                    medicine_name=brand,
                                    generic_name=generic,
                                    strength=parse_generic_and_strength(generic),
                                    dosage_form=form,
                                    available=(availability != "NO"),
                                )
                                created_count += 1
                        elif not current:
                            skipped_count += 1
                            continue

                        if current and substitutes:
                            for alt_name in split_substitutes(substitutes):
                                if alt_name.lower() == current.medicine_name.lower():
                                    continue
                                alt = Medicine.objects.filter(
                                    medicine_name__iexact=alt_name
                                ).first()
                                if not alt:
                                    alt = Medicine.objects.create(
                                        medicine_name=alt_name,
                                        generic_name="",
                                        strength="",
                                        dosage_form=current.dosage_form,
                                        # Unknown availability must not be assumed.
                                        available=False,
                                    )
                                    created_count += 1
                                _, created = AlternativeMedicine.objects.get_or_create(
                                    medicine=current,
                                    alternative_medicine=alt,
                                    defaults={"reason": "Listed in supplied substitution workbook; pharmacist confirmation required"},
                                )
                                if created:
                                    alt_count += 1

            self.stdout.write(f"Processed {path.name}.")

        self.stdout.write(self.style.SUCCESS(
            f"Import finished. Medicines created: {created_count}; "
            f"medicines updated: {updated_count}; alternative links created: "
            f"{alt_count}; skipped rows: {skipped_count}."
        ))