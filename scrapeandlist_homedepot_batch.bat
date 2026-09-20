@echo off
REM Home Depot -> PriceYak: scrape homedepot_urls.txt and list what passes the
REM filters, with the uploader draining the queue concurrently (mirror of
REM scrapeandlist_newegg_batch.bat). Extra args pass through to the scraper,
REM e.g.  scrapeandlist_homedepot_batch.bat --max-urls 20 --max-items 100
REM Dry run (no listing):  python scrape_homedepot_incremental.py --dry-run --max-urls 10
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set MIN_PRICE=50
set MAX_PRICE=150

echo Starting concurrent Home Depot scraping and uploading...
echo "" > ..\data\listme_homedepot.txt

echo Starting Home Depot batch uploader monitor...
start /B python batch_uploader_homedepot.py

echo Starting incremental Home Depot scraper...
python scrape_homedepot_incremental.py --min-price %MIN_PRICE% --max-price %MAX_PRICE% %*

echo:
echo Scraping completed. Batch uploader will continue until all items are processed.
echo Check ..\data\homedepot_scrape_status.json for progress.
