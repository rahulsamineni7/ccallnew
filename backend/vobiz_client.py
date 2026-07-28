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
        self.auth_id = os.environ.get('VOBIZ_AUTH_ID')
        self.auth_token = os.environ.get('VOBIZ_AUTH_TOKEN')
        self.base_url = "https://api.vobiz.ai/api/v1/account"
        self.max_retries = 3
        
    def get_current_balance(self, currency: str = "INR") -> Optional[float]:
        if not self.auth_id or not self.auth_token:
            logger.error("Missing credentials. Cannot fetch Vobiz balance.")
            return None
            
        url = f"{self.base_url}/{self.auth_id}/balance/{currency}"
        headers = {
            'X-Auth-ID': self.auth_id, 
            'X-Auth-Token': self.auth_token, 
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
