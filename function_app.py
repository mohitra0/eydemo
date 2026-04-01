import azure.functions as func
import logging
import json
import os
import re
import asyncio
from bs4 import BeautifulSoup
from datetime import datetime
from playwright.async_api import async_playwright
import PyPDF2
import pandas as pd
import io

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

# Folder where scraped .txt files will be saved (same directory as this file)
OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "scraped_output")

# Hardcoded URLs to scrape dynamically at the same time
STATIC_URLS = [
    "https://bidplus.gem.gov.in/all-bids",
    # Add more URLs here...
]

async def scrape_single_url(url: str, save: bool) -> dict:
    """Scrapes a single URL and optionally saves it."""
    logging.info(f"Fetching page with Playwright: {url}")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
            page = await context.new_page()
            await page.goto(url, wait_until="networkidle", timeout=60000)
            await page.wait_for_timeout(2000)
            html_content = await page.content()
            await browser.close()

        soup = BeautifulSoup(html_content, "lxml")
        for tag in soup(["script", "style", "meta", "noscript", "head"]):
            tag.decompose()

        raw_text = soup.get_text(separator="\n")
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]

        logging.info(f"Successfully scraped {len(lines)} lines from {url}")

        saved_file = None
        if save:
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            domain = re.sub(r"[^\w\-]", "_", url.split("//")[-1].split("/")[0])
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"url_{domain}_{timestamp}.txt"
            filepath = os.path.join(OUTPUT_DIR, filename)

            with open(filepath, "w", encoding="utf-8") as f:
                f.write(f"URL: {url}\n")
                f.write(f"Scraped at: {datetime.now().isoformat()}\n")
                f.write(f"Total lines: {len(lines)}\n")
                f.write("=" * 60 + "\n\n")
                f.write("\n".join(lines))
            saved_file = filepath

        return {
            "status": "success",
            "source": url,
            "type": "url",
            "total_lines": len(lines),
            "saved_to": saved_file,
            "text": lines
        }
    except Exception as e:
        logging.error(f"Error scraping URL {url}: {e}")
        return {"status": "error", "source": url, "type": "url", "message": str(e)}

def extract_pdf_text(file_bytes: bytes) -> list:
    """Extracts text from a PDF file."""
    reader = PyPDF2.PdfReader(io.BytesIO(file_bytes))
    lines = []
    for page in reader.pages:
        text = page.extract_text()
        if text:
            # Split by newline and strip empty strings
            page_lines = [line.strip() for line in text.split("\n") if line.strip()]
            lines.extend(page_lines)
    return lines

def extract_excel_text(file_bytes: bytes) -> list:
    """Extracts text from all sheets in an Excel file."""
    lines = []
    # Read all sheets into an ordered dictionary of DataFrames
    dfs = pd.read_excel(io.BytesIO(file_bytes), sheet_name=None, engine="openpyxl")
    for sheet_name, df in dfs.items():
        lines.append(f"--- Sheet: {sheet_name} ---")
        # Convert dataframe to string, row by row
        csv_str = df.to_csv(index=False, sep="\t")
        sheet_lines = [line.strip() for line in csv_str.split("\n") if line.strip()]
        lines.extend(sheet_lines)
    return lines

@app.route(route="scrape_website", methods=["GET", "POST"])
async def scrape_website(req: func.HttpRequest) -> func.HttpResponse:
    """
    Azure Function to concurrently scrape multiple URLs and optionally extract text from uploaded PDF/Excel files.

    Query Parameters:
        url (str): The specific website URL to scrape. If provided, STATIC_URLS is ignored.
        save (str): Pass 'true' to save the extracted text to .txt files.

    Form-Data (POST):
        Send files via 'multipart/form-data'. 
        The key doesn't matter (e.g. 'file1', 'document').
    """
    logging.info("scrape_website function triggered.")

    # Get save param from url or json body (if present)
    save = req.params.get("save", "false").lower() == "true"
    url = req.params.get("url")
    if not save or not url:
        try:
            req_body = req.get_json()
            if not save:
                save = str(req_body.get("save", "false")).lower() == "true"
            if not url:
                url = req_body.get("url")
        except Exception:
            pass

    results = {"urls": [], "files": []}

    try:
        # 1. Scrape URLs concurrently (or specific URL if provided)
        urls_to_scrape = [url] if url else STATIC_URLS
        
        if urls_to_scrape:
            logging.info(f"Starting concurrent scrape of {len(urls_to_scrape)} URLs.")
            tasks = [scrape_single_url(u, save) for u in urls_to_scrape]
            url_results = await asyncio.gather(*tasks)
            results["urls"] = list(url_results)

        # 2. Process uploaded files (if any)
        # Using req.files, which handles multipart/form-data
        for file_key, uploaded_file in req.files.items():
            filename = uploaded_file.filename
            file_bytes = uploaded_file.read()
            
            logging.info(f"Processing uploaded file: {filename}")
            
            lines = []
            file_type = "unknown"
            
            try:
                if filename.lower().endswith(".pdf"):
                    lines = extract_pdf_text(file_bytes)
                    file_type = "pdf"
                elif filename.lower().endswith((".xlsx", ".xls")):
                    lines = extract_excel_text(file_bytes)
                    file_type = "excel"
                else:
                    results["files"].append({
                        "status": "skipped",
                        "source": filename,
                        "message": "Unsupported file extension. Only .pdf, .xlsx, .xls are supported."
                    })
                    continue
                
                saved_file = None
                if save and lines:
                    os.makedirs(OUTPUT_DIR, exist_ok=True)
                    safe_name = re.sub(r"[^\w\-]", "_", filename.split(".")[0])
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    out_filename = f"file_{safe_name}_{timestamp}.txt"
                    filepath = os.path.join(OUTPUT_DIR, out_filename)

                    with open(filepath, "w", encoding="utf-8") as f:
                        f.write(f"File: {filename}\n")
                        f.write(f"Extracted at: {datetime.now().isoformat()}\n")
                        f.write(f"Total lines: {len(lines)}\n")
                        f.write("=" * 60 + "\n\n")
                        f.write("\n".join(lines))
                    saved_file = filepath

                results["files"].append({
                    "status": "success",
                    "source": filename,
                    "type": file_type,
                    "total_lines": len(lines),
                    "saved_to": saved_file,
                    "text": lines
                })

            except Exception as e:
                logging.error(f"Error extracting {filename}: {e}")
                results["files"].append({
                    "status": "error",
                    "source": filename,
                    "message": str(e)
                })

        # Return combined results
        return func.HttpResponse(
            json.dumps(results, ensure_ascii=False, indent=2),
            status_code=200,
            mimetype="application/json"
        )

    except Exception as e:
        logging.error(f"Unexpected error: {str(e)}")
        return func.HttpResponse(
            json.dumps({"status": "error", "message": f"An unexpected error occurred: {str(e)}"}),
            status_code=500,
            mimetype="application/json"
        )
