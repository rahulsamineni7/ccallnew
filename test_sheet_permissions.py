import asyncio
import os
import sys
import httpx

sys.path.insert(0, '/opt/zyphra')
from backend.supabase_client import supabase_adapter
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI

sheet_id = '1Ay6wmrjB1kHjUtHn3bey4RWSKiW1kQcpNEkhLfyDOV8'

async def test():
    profs = supabase_adapter.client.table('user_profiles').select('*').execute().data or []
    print(f'Found {len(profs)} profiles in DB')
    
    for p in profs:
        uid = p.get('id')
        email = p.get('email')
        rf = p.get('google_refresh_token')
        print(f'User {email} (id={uid}): refresh_token={bool(rf)}')
        if not rf:
            continue
        try:
            cred = Credentials(
                token=None,
                refresh_token=rf,
                token_uri=TOKEN_URI,
                client_id=CLIENT_ID,
                client_secret=CLIENT_SECRET,
                scopes=['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/calendar', 'https://www.googleapis.com/auth/drive.readonly']
            )
            cred.refresh(Request())
            tok = cred.token
            print(f'  Successfully refreshed token for {email}!')
            
            # 1. Fetch sheet metadata to see tab names and permissions
            meta_url = f'https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}'
            headers = {'Authorization': f'Bearer {tok}'}
            async with httpx.AsyncClient() as client:
                resp = await client.get(meta_url, headers=headers)
                print(f'  Sheet Metadata HTTP {resp.status_code}')
                if resp.status_code == 200:
                    data = resp.json()
                    sheets = [s['properties']['title'] for s in data.get('sheets', [])]
                    print(f'  Sheet Tabs: {sheets}')
                    
                    # 2. Try appending a test row to first sheet tab
                    tab_name = sheets[0] if sheets else 'Sheet1'
                    app_url = f'https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{tab_name}!A:E:append?valueInputOption=USER_ENTERED'
                    payload = {'values': [['Test Patient', '+917569247122', 'Test Inquiry', '2026-09-10', '17:58']]}
                    app_resp = await client.post(app_url, headers=headers, json=payload)
                    print(f'  Append to {tab_name} HTTP {app_resp.status_code}: {app_resp.text[:300]}')
                else:
                    print(f'  Error details: {resp.text[:300]}')
        except Exception as e:
            print(f'  Failed for {email}: {e}')

asyncio.run(test())
