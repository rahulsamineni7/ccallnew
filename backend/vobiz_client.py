import os
import requests
import json
import time
import logging
from typing import Optional
from dotenv import load_dotenv

load_dotenv()

# Setup structured logging
logger = logging.getLogger(__name__)
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

class VobizClient:
    def __init__(self):
        self.plivo_auth_id = os.environ.get("PLIVO_AUTH_ID", "REDACTED_PLIVO_AUTH_ID")
        self.plivo_auth_token = os.environ.get("PLIVO_AUTH_TOKEN", "REDACTED_PLIVO_AUTH_TOKEN")
        self.vobiz_auth_id = os.environ.get('VOBIZ_AUTH_ID', "REDACTED_VOBIZ_AUTH_ID")
        self.vobiz_auth_token = os.environ.get('VOBIZ_AUTH_TOKEN', "REDACTED_VOBIZ_AUTH_TOKEN")
        self.base_url = "https://api.vobiz.ai/api/v1/account"
        self.max_retries = 3
        
    def get_current_balance(self, currency: str = "INR", provider: Optional[str] = None) -> Optional[float]:
        if not provider:
            provider = os.environ.get("TELEPHONY_PROVIDER", "plivo").lower()

        if provider == "plivo":
            try:
                import plivo
                client = plivo.RestClient(auth_id=self.plivo_auth_id, auth_token=self.plivo_auth_token)
                acc = client.account.get()
                if hasattr(acc, 'cash_credits') and acc.cash_credits is not None:
                    return float(acc.cash_credits)
            except Exception as e:
                logger.error(f"Failed to fetch Plivo balance: {e}")
                return None

        if not self.vobiz_auth_id or not self.vobiz_auth_token:
            logger.error("Missing Vobiz credentials. Cannot fetch Vobiz balance.")
            return None
            
        url = f"{self.base_url}/{self.vobiz_auth_id}/balance/{currency}"
        headers = {
            'X-Auth-ID': self.vobiz_auth_id, 
            'X-Auth-Token': self.vobiz_auth_token, 
            'Accept': 'application/json'
        }
        
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = requests.get(url, headers=headers, timeout=10)
                if resp.status_code == 200:
                    data = resp.json()
                    if 'balance' in data:
                        return float(data['balance'])
                    else:
                        logger.error(f"Unexpected JSON structure from Vobiz API: {data}")
                        return None
                elif resp.status_code == 429:
                    logger.warning(f"Vobiz API rate limit (429) hit on attempt {attempt}")
                else:
                    logger.error(f"API Error {resp.status_code}: {resp.text}")
                    return None
            except requests.exceptions.Timeout:
                logger.warning(f"Timeout fetching balance on attempt {attempt}")
            except Exception as e:
                logger.error(f"Exception fetching balance on attempt {attempt}: {e}")
            
            # Exponential backoff on failure (only if it's not the last attempt)
            if attempt < self.max_retries:
                time.sleep(2 ** attempt)
                
        logger.error("Failed to fetch Vobiz balance after all retries.")
        return None

if __name__ == "__main__":
    client = VobizClient()
    bal = client.get_current_balance()
    logger.info(f"Current Vobiz Balance: {bal}")
