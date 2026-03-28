import time
import os
import json
import functions_framework
import gspread
import requests
from bs4 import BeautifulSoup
import google.generativeai as genai
from google.oauth2.service_account import Credentials

# --- Configuration ---
SCOPES = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive"
]
CREDENTIALS_FILE = 'credentials.json'

# --- Global Setup ---
try:
    if os.path.exists(CREDENTIALS_FILE):
        creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
        client = gspread.authorize(creds)
    else:
        print(f"❌ [CRITICAL_INIT_ERROR] {CREDENTIALS_FILE} not found.")
        client = None

    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
    if GEMINI_API_KEY:
        genai.configure(api_key=GEMINI_API_KEY)
        try:
             # User requested gemini-2.0-flash-lite for this function
             model = genai.GenerativeModel('gemini-2.0-flash-lite', generation_config={"response_mime_type": "application/json"})
        except:
             print("⚠️ [INIT-WARN] gemini-2.0-flash-lite failed, falling back to gemini-2.0-flash.")
             model = genai.GenerativeModel('gemini-2.0-flash', generation_config={"response_mime_type": "application/json"})
    else:
        print("⚠️ [WARNING] GEMINI_API_KEY not found.")
        model = None

except Exception as e:
    print(f"❌ [CRITICAL_INIT_ERROR] Global init failed: {e}")
    client = None
    model = None


def scrape_clean_text(url):
    """
    Fetches URL and extracts clean body text to improve AI quality.
    """
    print(f"🕷️ [SCRAPE] Fetching content from: {url}")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, 'html.parser')
            
            # Remove junk
            for script in soup(["script", "style", "nav", "footer", "header", "aside"]):
                script.extract()
                
            text = soup.get_text(separator=' ')
            
            # Clean whitespace
            lines = (line.strip() for line in text.splitlines())
            chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
            clean_text = '\n'.join(chunk for chunk in chunks if chunk)
            
            # Truncate to avoid context window overload (approx 5000 chars is plenty for news)
            return clean_text[:5000]
            
    except Exception as e:
        print(f"⚠️ [SCRAPE-ERROR] Failed to scrape {url}: {e}")
    
    return ""  # Return empty if failed so we can fall back to summary

def clean_json_text(text):
    """
    Removes markdown fences if AI adds them (common with some models).
    """
    cleaned = text.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    if cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


@functions_framework.http
def process_news_queue(request):
    """
    Cloud Function to process 'BEKLIYOR' news items with High Score (>=5).
    Generates content for various channels and updates Sheets.
    """
    print("🚀 [START] Starting Ghostwriter Queue Processor (v3 - Optimized JSON & Batching)...")
    
    SHEET_ID = os.environ.get("SHEET_ID")
    if not client or not SHEET_ID:
        print("❌ [CRITICAL] Server misconfigured.")
        return json.dumps({"status": "error", "message": "Config missing"}), 500

    processed_count = 0
    
    try:
        sh = client.open_by_key(SHEET_ID)
        sheet = sh.get_worksheet(0)
        records = sheet.get_all_records()
        print(f"📊 [SHEET] Fetched {len(records)} rows from sheet.")

        updates_made = 0
        
        for i, row in enumerate(records):
            # Reduced Limit to 2 per run to prevent processing timeouts
            # if updates_made >= 2:
            #     print("🛑 [LIMIT] Reached 2 articles limit (Timeout Safety). Stopping.")
            #     break

            row_index = i + 2
            
            # --- FILTERING ---
            status = str(row.get('Durum', '')).strip()
            score_val = row.get('Puan', 0)
            
            try:
                score = int(score_val)
            except:
                score = 0
            
            if status == "BEKLIYOR" and score >= 5:
                title = row.get('Orijinal Başlık', '')
                url = row.get('Haber Linki', '')
                summary_fallback = row.get('Özet', '')
                
                print(f"✍️ [PROCESS] Generating content for: {title} (Score: {score})")
                
                # --- SCRAPING ---
                scraped_text = scrape_clean_text(url)
                
                # Use scraped text if valid, otherwise fallback to summary
                context_text = scraped_text if len(scraped_text) > 100 else summary_fallback
                
                if len(context_text) < 50:
                    print(f"⚠️ [SKIP] Content too short/unavailable for: {title}")
                    continue

                # --- GEMINI PROMPT (STRICT & OPTIMIZED FOR JSON) ---
                prompt = f"""
                GİRDİ METNİ: {context_text}
                KAYNAK URL: {url}

                GÖREV: Bu haberi "Pixera" için derinlemesine bir "İnceleme Makalesi"ne dönüştür.
                HEDEF UZUNLUK: EN AZ 600 KELİME.

                TEKNİK FORMATLAMA (JSON HATASINI ÖNLEMEK İÇİN):
                1. HTML YAPISI: Sadece <h2>, <p>, <ul>, <li> kullan.
                2. TIRNAK İŞARETLERİ (ÇOK ÖNEMLİ):
                   - HTML etiketlerinin içindeki nitelikler için SADECE TEK TIRNAK (') kullan.
                   - Örnek DOĞRU: <p class='metin'>
                   - Örnek YANLIŞ: <p class="metin"> (Bu JSON'ı bozar!)
                3. GÖRÜNÜM:
                   - Her HTML etiketinden sonra okunaklılık için iki satır boşluk (\\n\\n) bırak.
                4. ASLA `##`, `**`, `<strong>` kullanma.

                İÇERİK:
                - Türkçe, 3. şahıs anlatımı, "Ben/Bence" yasak.
                - Sadece çeviri yapma, sektörel yorum kat.

                ÇIKTI FORMATI (Strict JSON):
                {{
                  "baslik": "Tık tuzağı olmayan zeki başlık",
                  "site_metni": "Kurallara uygun, tek tırnaklı, \\n\\n ile ayrılmış HTML metni",
                  "instagram": "Instagram metni",
                  "twitter": "X metni",
                  "linkedin": "LinkedIn metni",
                  "kaynakca": "Site Adı - URL"
                }}
                """
                
                try:
                    # --- Retry Logic ---
                    max_retries = 3
                    retry_delay = 5 
                    response = None
                    
                    for attempt in range(max_retries):
                        try:
                            print(f"🤖 [AI] Sending request to Gemini (Attempt {attempt + 1}/{max_retries})...")
                            # Try generating
                            response = model.generate_content(prompt)
                            # If successful, clean and validate immediately to ensure it's not a dummy 200 OK with empty body
                            if not response.text:
                                raise ValueError("Empty response text")
                            break # Success
                            
                        except Exception as e_api:
                            error_str = str(e_api)
                            if "503" in error_str or "429" in error_str:
                                print(f"⚠️ [AI-WARN] Service unavailable (503/429). Retrying in {retry_delay}s...")
                                time.sleep(retry_delay)
                            else:
                                raise e_api # Fatal error, don't retry

                    if not response:
                        print(f"❌ [AI-FAIL] Max retries exceeded for: {title}")
                        continue
                        
                    raw_text = clean_json_text(response.text)
                    
                    try:
                        content = json.loads(raw_text)
                    except json.JSONDecodeError as json_idx:
                        print(f"❌ [AI-JSON-ERROR] Raw Response: {raw_text[:200]}...")  # Log start of response for debug
                        raise json_idx

                    # --- UPDATE SHEET ---
                    update_values = [[
                        content.get('baslik', ''),
                        content.get('site_metni', ''),
                        content.get('instagram', ''),
                        content.get('twitter', ''),
                        content.get('linkedin', '')
                    ]]
                    
                    # Write to cols I-M
                    sheet.update(values=update_values, range_name=f"I{row_index}:M{row_index}")
                    
                    # Update Status (H)
                    sheet.update_cell(row_index, 8, "TASLAK_HAZIR")
                    
                    print(f"✅ [SUCCESS] Updated Row {row_index} for '{title}'")
                    updates_made += 1
                    
                except Exception as e_gen:
                    print(f"❌ [AI-ERROR] Failed generating/parsing for '{title}': {e_gen}")
                    continue
            

        print(f"🏁 [FINISHED] Ghostwriter run complete. Processed {updates_made} articles.")
        return json.dumps({"status": "success", "processed": updates_made}), 200

    except Exception as e:
        print(f"❌ [CRITICAL] Execution failed: {e}")
        return json.dumps({"status": "error", "message": str(e)}), 500
