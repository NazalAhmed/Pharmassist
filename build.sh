#!/usr/bin/env bash
# Exit on error
set -o errexit

# Install Tesseract OCR
apt-get update
apt-get install -y tesseract-ocr

pip install -r requirements.txt

python manage.py collectstatic --no-input

python manage.py migrate

python manage.py import_medicines medicine_substitutes.xlsx WORKSHEET.xlsx || true