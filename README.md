# BOM → DD1750 (Flask v5 OCR-by-columns)

This build OCRs each BOM page and reads three regions:
- Description column
- Material/NSN digits within description region
- OH QTY from far-right column

Rules:
- Unit of issue = EA
- Running spares = 0
- Drops OH QTY = 0
- 18 items per DD1750 page, merged into a single multi-page PDF

Deploy on Railway: push repo, clear build cache, redeploy.
