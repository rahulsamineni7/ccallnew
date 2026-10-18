import os
from dotenv import load_dotenv

load_dotenv()

try:
    from supabase import create_client, Client
except ImportError:
    print("[WARN] 'supabase' module not found. Run: pip install supabase")
    Client = object

class SupabaseAdapter:
    def __init__(self):
        url: str = os.environ.get("SUPABASE_URL")
        key: str = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
        if not url or not key:
            print("[WARN] Supabase Credentials Missing.")
            self.client = None
        else:
            self.client: Client = create_client(url, key)

    # ══════════════════════════════════════════════════════════════════
    # USER PROFILES
    # ══════════════════════════════════════════════════════════════════

    def get_user_profile(self, user_id: str):
        if not self.client: return None
        try:
            response = self.client.table("user_profiles").select("*").eq("user_id", user_id).single().execute()
            return response.data
        except Exception as e:
            print(f"[Supabase] Get Profile Error: {e}")
            return None

    def create_user_profile(self, user_id: str, display_name: str = None):
        if not self.client: return False
        try:
            self.client.table("user_profiles").insert({"user_id": user_id, "display_name": display_name}).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Create Profile Error: {e}")
            return False

    # ══════════════════════════════════════════════════════════════════
    # GOOGLE TOKENS
    # ══════════════════════════════════════════════════════════════════

    def get_google_tokens(self, user_id: str):
        if not self.client: return None
        try:
            response = self.client.table("user_profiles").select("google_refresh_token").eq("user_id", user_id).single().execute()
            if response.data and response.data.get("google_refresh_token"):
                return {"refresh_token": response.data.get("google_refresh_token")}
            return None
        except Exception:
            return None

    def store_google_refresh_token(self, user_id: str, refresh_token: str):
        if not self.client: return False
        try:
            self.client.table("user_profiles").upsert({
                "user_id": user_id,
                "google_refresh_token": refresh_token,
                "updated_at": "now()"
            }, on_conflict="user_id").execute()
            print(f"[Supabase] Stored Google Refresh Token for {user_id}")
            return True
        except Exception as e:
            print(f"[Supabase] Store Token Error: {e}")
            return False

    # ══════════════════════════════════════════════════════════════════
    # UNIFIED CALLS TABLE
    # ══════════════════════════════════════════════════════════════════

    def log_call(self, user_id: str, direction: str = "inbound", call_sid: str = None,
                 from_number: str = None, to_number: str = None, transcript: str = "",
                 status: str = "in-progress", system_prompt: str = None,
                 metadata: dict = None, agent_id: str = None, call_id: int = None):
        if not self.client: return None
        try:
            import json
            meta_json = metadata if isinstance(metadata, dict) else {}
            if isinstance(metadata, str):
                try: meta_json = json.loads(metadata)
                except: meta_json = {"raw": metadata}

            data = {
                "user_id": user_id,
                "direction": direction,
                "transcript": transcript,
                "status": status,
                "system_prompt": system_prompt,
                "metadata": meta_json,
            }
            if call_sid: data["call_sid"] = call_sid
            if from_number: data["from_number"] = from_number
            if to_number: data["to_number"] = to_number
            if agent_id: data["agent_id"] = agent_id

            if call_id:
                response = self.client.table("calls").update(data).eq("id", call_id).execute()
            else:
                data["created_at"] = "now()"
                response = self.client.table("calls").insert(data).execute()

            if response.data:
                return response.data[0]['id']
        except Exception as e:
            print(f"[Supabase] Log Call Error: {e}")
        return None

    def get_calls(self, user_id: str, direction: str = None, agent_id: str = None,
                  offset: int = 0, limit: int = 50):
        if not self.client: return []
        try:
            q = self.client.table("calls").select("*").eq("user_id", user_id)
            if direction:
                q = q.eq("direction", direction)
            if agent_id:
                q = q.eq("agent_id", agent_id)
            response = q.order("created_at", desc=True).range(offset, offset + limit - 1).execute()
            return response.data or []
        except Exception as e:
            print(f"[Supabase] Get Calls Error: {e}")
            return []

    def get_call_by_id(self, call_id: int):
        if not self.client: return None
        try:
            response = self.client.table("calls").select("*").eq("id", call_id).single().execute()
            return response.data
        except Exception as e:
            print(f"[Supabase] Get Call By ID Error: {e}")
            return None

    def get_call_by_sid(self, call_sid: str):
        if not self.client: return None
        try:
            response = self.client.table("calls").select("*").eq("call_sid", call_sid).execute()
            if response.data:
                return response.data[0]
            return None
        except Exception as e:
            print(f"[Supabase] Get Call By SID Error: {e}")
            return None

    def update_call(self, call_id: int, data: dict):
        if not self.client: return False
        try:
            self.client.table("calls").update(data).eq("id", call_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Update Call Error: {e}")
            return False

    def update_call_by_sid(self, call_sid: str, data: dict):
        if not self.client: return False
        try:
            self.client.table("calls").update(data).eq("call_sid", call_sid).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Update Call By SID Error: {e}")
            return False

    def end_call(self, call_id: int):
        return self.update_call(call_id, {"status": "completed"})

    def update_call_status(self, call_id, status):
        return self.update_call(call_id, {"status": status})

    def update_call_analysis(self, call_id: int, status: str, result: str):
        if not self.client: return False
        try:
            import json
            try: res_json = json.loads(result)
            except: res_json = {"raw": result}
            self.client.table("calls").update({"status": status, "metadata": res_json}).eq("id", call_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Update Analysis Error: {e}")
            return False

    def check_is_outbound_call(self, call_sid: str) -> bool:
        if not self.client: return False
        try:
            res = self.client.table("calls").select("direction").eq("call_sid", call_sid).execute()
            return any(r.get("direction") == "outbound" for r in (res.data or []))
        except:
            return False

    # Legacy compatibility aliases
    def get_calls_by_agent(self, user_id: str, agent_id: str):
        return self.get_calls(user_id, agent_id=agent_id)

    def append_to_transcript(self, call_id: int, text_chunk: str):
        if not self.client: return False
        try:
            curr = self.client.table("calls").select("transcript").eq("id", call_id).single().execute()
            if curr.data:
                new_text = (curr.data['transcript'] or "") + text_chunk + "\n"
                self.client.table("calls").update({"transcript": new_text}).eq("id", call_id).execute()
                return True
        except Exception as e:
            print(f"[Supabase] Append Transcript Error: {e}")
        return False

    def update_call_transcript(self, call_id: int, transcript: str):
        return self.update_call(call_id, {"transcript": transcript, "status": "completed"})

    def update_outbound_call_transcript(self, call_id: str, transcript: str):
        return self.update_call(int(call_id) if str(call_id).isdigit() else 0, {"transcript": transcript, "status": "processing"})

    def get_outbound_call_by_id(self, call_id):
        return self.get_call_by_id(int(call_id) if str(call_id).isdigit() else 0)

    def get_outbound_call_by_sid(self, call_sid: str):
        return self.get_call_by_sid(call_sid)

    def update_outbound_call_analysis(self, call_id: str, status: str, result: str):
        return self.update_call_analysis(int(call_id) if str(call_id).isdigit() else 0, status, result)

    # ══════════════════════════════════════════════════════════════════
    # APP OPTIONS (legacy — kept for transition, reads from agents now)
    # ══════════════════════════════════════════════════════════════════

    def get_app_options(self, user_id: str):
        if not self.client: return {}
        try:
            response = self.client.table("app_options").select("*").eq("user_id", user_id).single().execute()
            return response.data if response.data else {}
        except Exception:
            return {}

    def save_app_options(self, user_id: str, options: dict):
        if not self.client: return False
        try:
            options['user_id'] = user_id
            options['updated_at'] = 'now()'
            self.client.table("app_options").upsert(options).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Save Options Error: {e}")
            return False

    # ══════════════════════════════════════════════════════════════════
    # USER LOOKUP
    # ══════════════════════════════════════════════════════════════════

    def get_user_id_by_email(self, email: str):
        service_role_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        url = os.environ.get("SUPABASE_URL")
        if not service_role_key or not url: return None
        try:
            admin_client = create_client(url, service_role_key)
            user_response = admin_client.auth.admin.list_users()
            for u in user_response:
                if u.email == email:
                    return u.id
        except Exception as e:
            print(f"[Supabase Admin] Lookup Error: {e}")
        return None

    def get_user_by_subaccount_sid(self, subaccount_sid: str):
        return None

    def get_user_by_number(self, phone_number: str):
        """Lookup user via agent_phone_mappings → agents → user_id"""
        if not self.client: return None
        try:
            agent = self.get_agent_by_phone(phone_number)
            if agent:
                return agent.get("user_id")
            return None
        except Exception as e:
            print(f"[Supabase] Number Lookup Error: {e}")
            return None

    def get_leads(self, user_id: str):
        if not self.client: return []
        try:
            return self.client.table("leads").select("*").eq("user_id", user_id).order("created_at", desc=True).execute().data
        except Exception:
            return []

    def decode_jwt(self, token):
        try:
            import jwt
            return jwt.decode(token, options={"verify_signature": False})
        except Exception:
            return {}

    # ══════════════════════════════════════════════════════════════════
    # WORKFLOWS (renamed from app_workflows)
    # ══════════════════════════════════════════════════════════════════

    def get_workflows(self, user_id: str):
        if not self.client: return []
        try:
            res = self.client.table("workflows").select("*").eq("user_id", user_id).execute()
            return res.data if res.data else []
        except: return []

    def get_workflow_by_id(self, workflow_id: str, user_id: str = None):
        if not self.client: return None
        try:
            query = self.client.table("workflows").select("*").eq("id", workflow_id)
            if user_id:
                query = query.eq("user_id", user_id)
            res = query.single().execute()
            return res.data
        except Exception as e:
            print(f"[Supabase] Get Workflow Error: {e}")
            return None

    def get_active_workflow_for_trigger(self, user_id: str, trigger_type: str, run_on: str = 'inbound'):
        if not self.client: return None
        try:
            res = self.client.table("workflows")\
                .select("*")\
                .eq("user_id", user_id)\
                .eq("is_active", True)\
                .execute()
            workflows = res.data or []
            for wf in workflows:
                trigger_config = wf.get("trigger_config", {}) or {}
                if trigger_config.get("trigger_type") == trigger_type:
                    config_run_on = trigger_config.get("run_on", "all")
                    if run_on == 'all' or config_run_on == run_on or config_run_on == "all":
                        return wf
            return None
        except Exception as e:
            print(f"[Supabase] Trigger Lookup Error: {e}")
            return None

    def save_workflow(self, user_id: str, workflow_data: dict):
        if not self.client: return None
        try:
            data = {**workflow_data, "user_id": user_id}
            wf_id = data.get("id")
            if wf_id:
                res = self.client.table("workflows").update(data).eq("id", wf_id).eq("user_id", user_id).execute()
            else:
                trigger_config = data.get("trigger_config", {}) or {}
                run_on = trigger_config.get("run_on", "inbound")
                all_wf = self.client.table("workflows").select("id,trigger_config").eq("user_id", user_id).execute()
                existing_id = None
                if all_wf.data:
                    for wf in all_wf.data:
                        tc = wf.get("trigger_config") or {}
                        if tc.get("run_on", "inbound") == run_on:
                            existing_id = wf["id"]
                            break
                if existing_id:
                    data["id"] = existing_id
                    res = self.client.table("workflows").update(data).eq("id", existing_id).execute()
                else:
                    res = self.client.table("workflows").insert(data).execute()
            if res.data:
                return res.data[0]
        except Exception as e:
            print(f"[Supabase] Save Workflow Error: {e}")
        return None

    def delete_workflow(self, user_id: str, workflow_id: str):
        if not self.client: return False
        try:
            self.client.table("workflows").delete().eq("id", workflow_id).eq("user_id", user_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Delete Workflow Error: {e}")
            return False

    # ══════════════════════════════════════════════════════════════════
    # AGENTS CRUD
    # ══════════════════════════════════════════════════════════════════

    def get_agents(self, user_id: str):
        if not self.client: return []
        try:
            res = self.client.table("agents").select("*").eq("user_id", user_id).order("created_at").execute()
            return res.data or []
        except Exception as e:
            print(f"[Supabase] Get Agents Error: {e}")
            return []

    def get_agent_by_id(self, agent_id: str, user_id: str = None):
        if not self.client: return None
        try:
            q = self.client.table("agents").select("*").eq("id", agent_id)
            if user_id:
                q = q.eq("user_id", user_id)
            res = q.single().execute()
            return res.data
        except Exception as e:
            print(f"[Supabase] Get Agent Error: {e}")
            return None

    def create_agent(self, user_id: str, data: dict):
        if not self.client: return None
        try:
            row = {**data, "user_id": user_id}
            res = self.client.table("agents").insert(row).execute()
            return res.data[0] if res.data else None
        except Exception as e:
            print(f"[Supabase] Create Agent Error: {e}")
            return None

    def update_agent(self, agent_id: str, user_id: str, data: dict):
        if not self.client: return None
        try:
            data.pop("id", None)
            data.pop("user_id", None)
            res = self.client.table("agents").update(data).eq("id", agent_id).eq("user_id", user_id).execute()
            return res.data[0] if res.data else None
        except Exception as e:
            print(f"[Supabase] Update Agent Error: {e}")
            return None

    def delete_agent(self, agent_id: str, user_id: str):
        if not self.client: return False
        try:
            self.client.table("agents").delete().eq("id", agent_id).eq("user_id", user_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Delete Agent Error: {e}")
            return False

    def get_doctors_for_agent(self, agent_id: str):
        if not self.client: return []
        try:
            res = self.client.table("doctors").select("*").eq("agent_id", agent_id).execute()
            return res.data or []
        except Exception as e:
            print(f"[Supabase] Get Doctors Error: {e}")
            return []

    def get_doctor_by_id(self, doctor_id: str):
        if not self.client: return None
        try:
            res = self.client.table("doctors").select("*").eq("id", doctor_id).single().execute()
            return res.data
        except Exception as e:
            print(f"[Supabase] Get Doctor Error: {e}")
            return None

    def add_doctor(self, agent_id: str, name: str, calendar_id: str, is_walk_in: bool = False, aliases: list = None):
        if not self.client: return None
        try:
            row = {
                "agent_id": agent_id,
                "name": name,
                "calendar_id": calendar_id,
                "is_walk_in": is_walk_in,
                "aliases": aliases or []
            }
            res = self.client.table("doctors").insert(row).execute()
            return res.data[0] if res.data else None
        except Exception as e:
            print(f"[Supabase] Add Doctor Error: {e}")
            return None

    def delete_doctor(self, doctor_id: str):
        if not self.client: return False
        try:
            self.client.table("doctors").delete().eq("id", doctor_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] Delete Doctor Error: {e}")
            return False

    # Errors that mean "the connection was stale", not "the query is wrong". Supabase closes
    # idle HTTP/2 connections; the pooled client only finds out when it tries to reuse one,
    # and the retry then opens a fresh connection and succeeds. Live 2026-08-02 14:04: two
    # inbound calls in a row were HUNG UP ON with "the number you have called is currently
    # not available" because a ConnectionTerminated on this exact lookup was indistinguishable
    # from "no agent configured". The mapping was there the whole time (verified 6/6 seconds
    # later). The server had been idle ~2h20m, so any quiet period arms this.
    _TRANSIENT_DB_ERRORS = (
        "connectionterminated", "server disconnected", "connection reset",
        "remoteprotocolerror", "connection aborted", "broken pipe", "eof occurred",
        "timed out", "timeout", "connecterror", "readerror", "writeerror",
    )

    @classmethod
    def _is_transient_db_error(cls, exc) -> bool:
        blob = f"{type(exc).__name__} {exc}".lower()
        return any(sig in blob for sig in cls._TRANSIENT_DB_ERRORS)

    def get_agent_by_phone(self, phone_number: str, _raise_on_error: bool = False):
        """Resolve the agent that owns an inbound number.

        Returns None ONLY when no mapping exists. On a transient connection failure it
        retries once with a fresh connection, and if that also fails it RAISES — because
        `None` here means "this number has no agent", and the inbound handler answers that
        by hanging up on the caller. A database hiccup must never look like a config gap.
        Pass _raise_on_error=False to keep the old swallow-and-return-None behaviour for
        non-call-path callers.
        """
        if not self.client: return None
        digits = phone_number.replace("+", "").replace(" ", "")[-10:]
        _last = None
        for _attempt in (1, 2):
            try:
                # Filter in DB using ilike to avoid full table scan
                res = self.client.table("agent_phone_mappings").select("*, agents(*)").ilike("phone_number", f"%{digits}%").execute()
                if res.data and len(res.data) > 0:
                    return res.data[0].get("agents") or res.data[0]
                return None
            except Exception as e:
                _last = e
                if _attempt == 1 and self._is_transient_db_error(e):
                    print(f"[Supabase] Get Agent By Phone — transient ({type(e).__name__}), "
                          f"retrying on a fresh connection")
                    self._reset_client()
                    continue
                break
        print(f"[Supabase] Get Agent By Phone Error: {_last}")
        if _raise_on_error:
            raise _last
        return None

    def _reset_client(self):
        """Rebuild the Supabase client so the next call opens a NEW connection.

        The pooled httpx connection is what went stale; reusing the same client object just
        hands back the same dead socket. Best-effort — if re-creating fails we keep the old
        client and let the caller's error handling deal with it.
        """
        try:
            import os as _os
            from supabase import create_client as _cc
            _url = _os.environ.get("SUPABASE_URL", "")
            # Same names and same precedence as __init__ — a mismatch here would rebuild the
            # client with an anon key and silently lose service-role access.
            _key = (_os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
                    or _os.environ.get("SUPABASE_KEY", ""))
            if _url and _key:
                self.client = _cc(_url, _key)
                print("[Supabase] client rebuilt (fresh connection pool)")
        except Exception as _e:
            print(f"[Supabase] client rebuild failed: {_e}")

    def get_agent_phone_mappings(self, agent_id: str):
        if not self.client: return []
        try:
            res = self.client.table("agent_phone_mappings").select("*").eq("agent_id", agent_id).order("is_default", desc=True).execute()
            return res.data or []
        except Exception:
            return []

    def set_agent_phone_mapping(self, agent_id: str, phone_number: str, is_default: bool = False):
        if not self.client: return None
        try:
            res = self.client.table("agent_phone_mappings").upsert({
                "agent_id": agent_id, "phone_number": phone_number, "is_default": is_default,
            }, on_conflict="phone_number").execute()
            return res.data[0] if res.data else None
        except Exception as e:
            print(f"[Supabase] Set Phone Mapping Error: {e}")
            return None

    def delete_agent_phone_mapping(self, mapping_id: str):
        if not self.client: return False
        try:
            self.client.table("agent_phone_mappings").delete().eq("id", mapping_id).execute()
            return True
        except Exception:
            return False

    def get_agent_workflows(self, agent_id: str):
        if not self.client: return []
        try:
            res = self.client.table("workflows").select("*").eq("agent_id", agent_id).execute()
            return res.data or []
        except Exception:
            return []

    # ══════════════════════════════════════════════════════════════════
    # WALLET & BILLING
    # ══════════════════════════════════════════════════════════════════

    def get_wallet_balance(self, user_id: str) -> float:
        if not self.client: return 0.0
        try:
            res = self.client.table("user_wallets").select("balance").eq("user_id", user_id).single().execute()
            return float(res.data["balance"]) if res.data else 0.0
        except Exception as e:
            print(f"[Supabase] Get Balance Error: {e}")
            return 0.0

    def deduct_wallet_balance(self, user_id: str, amount: float, metadata: dict = None):
        if not self.client or amount <= 0: return False
        try:
            # Atomic deduction — only succeeds if balance >= amount
            res = self.client.rpc("deduct_balance", {"uid": user_id, "amt": round(amount, 4)}).execute()
            if res.data and res.data is True:
                self.create_wallet_transaction(user_id=user_id, amount=-amount)
                print(f"[Supabase] Wallet Deduct: {user_id} | -₹{amount}")
                return True
            # Fallback: direct update with WHERE balance >= amount
            res = self.client.table("user_wallets").update({
                "balance": self.client.table("user_wallets").select("balance").eq("user_id", user_id).single().execute().data["balance"] - amount,
                "updated_at": "now()"
            }).eq("user_id", user_id).gte("balance", amount).execute()
            if res.data:
                self.create_wallet_transaction(user_id=user_id, amount=-amount)
                print(f"[Supabase] Wallet Deduct (fallback): {user_id} | -₹{amount}")
                return True
            print(f"[Supabase] Wallet Deduct BLOCKED: {user_id} insufficient balance for ₹{amount}")
            return False
        except Exception as e:
            # If RPC doesn't exist, use simple deduction with balance check
            try:
                curr = self.get_wallet_balance(user_id)
                if curr < amount:
                    print(f"[Supabase] Wallet Deduct BLOCKED: {user_id} balance ₹{curr} < ₹{amount}")
                    return False
                new_bal = round(curr - amount, 4)
                self.client.table("user_wallets").update({"balance": new_bal, "updated_at": "now()"}).eq("user_id", user_id).execute()
                self.create_wallet_transaction(user_id=user_id, amount=-amount)
                print(f"[Supabase] Wallet Deduct: {user_id} | -₹{amount} | New: ₹{new_bal}")
                return True
            except Exception as e2:
                print(f"[Supabase] Deduct Balance Error: {e2}")
                return False

    def create_wallet_transaction(self, user_id: str, amount: float, **kwargs):
        if not self.client: return None
        try:
            tx_type = "debit" if amount < 0 else "credit"
            data = {"user_id": user_id, "amount": abs(amount), "type": tx_type, "created_at": "now()"}
            res = self.client.table("wallet_transactions").insert(data).execute()
            return res.data[0] if res.data else None
        except Exception:
            return None

    def top_up_wallet(self, user_id: str, amount: float, order_id: str, payment_id: str):
        if not self.client: return False
        try:
            curr = self.get_wallet_balance(user_id)
            new_bal = round(curr + amount, 4)
            self.client.table("user_wallets").update({"balance": new_bal, "updated_at": "now()"}).eq("user_id", user_id).execute()
            try:
                self.client.table("wallet_transactions").insert({
                    "user_id": user_id, "amount": amount, "type": "credit",
                    "reference": f"razorpay:{payment_id}", "created_at": "now()"
                }).execute()
            except Exception:
                pass
            print(f"[Supabase] Wallet Top-up: {user_id} | +₹{amount} | New: ₹{new_bal}")
            return True
        except Exception as e:
            print(f"[Supabase] Top-up Error: {e}")
            return False

    # ══════════════════════════════════════════════════════════════════
    # WAITLIST
    # ══════════════════════════════════════════════════════════════════

    def add_to_waitlist(self, user_id: str, phone: str, patient_name: str,
                        doctor_name: str, wanted_date: str, wanted_time: str,
                        wanted_start_iso: str, agent_id: str = None,
                        calendar_id: str = None, busy_event_id: str = None):
        """Insert a waitlist entry. Returns the created row (dict) or None.
        De-dupes: if this phone already has an ACTIVE entry for the same slot,
        returns that existing row instead of creating a duplicate."""
        if not self.client:
            return None
        try:
            # De-dupe on (phone, wanted_start_iso, active). If a row already exists, UPDATE
            # its name/doctor with the new (usually better) values rather than returning a
            # stale row — otherwise a corrected name spoken on a later turn is lost.
            existing = self.client.table("waitlist_entries").select("*") \
                .eq("phone", phone).eq("wanted_start_iso", wanted_start_iso) \
                .eq("status", "active").limit(1).execute()
            if existing.data:
                row0 = existing.data[0]
                patch = {}
                if patient_name and patient_name != row0.get("patient_name"):
                    patch["patient_name"] = patient_name
                if doctor_name and not row0.get("doctor_name"):
                    patch["doctor_name"] = doctor_name
                if patch:
                    patch["updated_at"] = "now()"
                    try:
                        upd = self.client.table("waitlist_entries").update(patch) \
                            .eq("id", row0["id"]).execute()
                        if upd.data:
                            return upd.data[0]
                    except Exception as _ue:
                        print(f"[Supabase] waitlist de-dupe update failed: {_ue}")
                return row0
            row = {
                "user_id": user_id,
                "agent_id": agent_id,
                "phone": phone,
                "patient_name": patient_name or "",
                "doctor_name": doctor_name or "",
                "calendar_id": calendar_id,
                "wanted_date": wanted_date,
                "wanted_time": wanted_time,
                "wanted_start_iso": wanted_start_iso,
                "busy_event_id": busy_event_id,
                "status": "active",
            }
            try:
                res = self.client.table("waitlist_entries").insert(row).execute()
                return res.data[0] if res.data else None
            except Exception as ie:
                # agent_id FK can fail if the resolved agent id isn't a live agents row
                # (stale/seed id). The waitlist only truly needs user_id — retry without it.
                if "agent_id" in str(ie) or "foreign key" in str(ie).lower():
                    print(f"[Supabase] add_to_waitlist: dropping bad agent_id and retrying ({ie})")
                    row["agent_id"] = None
                    res = self.client.table("waitlist_entries").insert(row).execute()
                    return res.data[0] if res.data else None
                raise
        except Exception as e:
            print(f"[Supabase] add_to_waitlist Error: {e}")
            return None

    def get_active_waitlist(self, limit: int = 200):
        """All active waitlist entries across tenants, earliest-first (queue order).
        Used by the background poller."""
        if not self.client:
            return []
        try:
            res = self.client.table("waitlist_entries").select("*") \
                .eq("status", "active").order("created_at").limit(limit).execute()
            return res.data or []
        except Exception as e:
            print(f"[Supabase] get_active_waitlist Error: {e}")
            return []

    def get_waitlist_by_status(self, status: str, limit: int = 200):
        """All waitlist entries in a given status, earliest-first (queue order)."""
        if not self.client:
            return []
        try:
            res = self.client.table("waitlist_entries").select("*") \
                .eq("status", status).order("created_at").limit(limit).execute()
            return res.data or []
        except Exception as e:
            print(f"[Supabase] get_waitlist_by_status Error: {e}")
            return []

    def get_waitlist_for_slot(self, wanted_start_iso: str):
        """Active entries for one exact slot, earliest-first (queue order)."""
        if not self.client:
            return []
        try:
            res = self.client.table("waitlist_entries").select("*") \
                .eq("status", "active").eq("wanted_start_iso", wanted_start_iso) \
                .order("created_at").execute()
            return res.data or []
        except Exception as e:
            print(f"[Supabase] get_waitlist_for_slot Error: {e}")
            return []

    def update_waitlist_entry(self, entry_id: str, fields: dict):
        """Patch a waitlist row (status, offer_call_uuid, offers_made, ...).
        Always stamps updated_at. Returns True on success."""
        if not self.client:
            return False
        try:
            payload = dict(fields or {})
            payload["updated_at"] = "now()"
            self.client.table("waitlist_entries").update(payload).eq("id", entry_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] update_waitlist_entry Error: {e}")
            return False

    def delete_waitlist_entry(self, entry_id: str):
        """Delete a waitlist row by id. Used by background worker to clear past/resolved entries."""
        if not self.client:
            return False
        try:
            self.client.table("waitlist_entries").delete().eq("id", entry_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] delete_waitlist_entry Error: {e}")
            return False

    # ── HUMAN ESCALATIONS ────────────────────────────────────────────────
    # Written BEFORE the transfer number is dialed, so whoever answers already has
    # context. See migrations/009_human_escalations.sql.

    def create_human_escalation(self, user_id: str, **fields):
        """Insert an escalation row and return it (dict) — or None if it could not be
        written. The caller MUST treat None as 'do not claim the admin has context',
        because the whole point of this row is that it exists before the phone rings."""
        if not self.client:
            return None
        try:
            payload = {"user_id": user_id}
            # Whitelist: an LLM-derived summary/reason flows in here, so never splat
            # arbitrary keys into the table.
            for k in ("agent_id", "call_uuid", "call_id", "caller_phone", "caller_name",
                      "direction", "language", "reason", "summary", "transcript",
                      "turn_count", "transfer_number", "transfer_state", "transfer_error",
                      "status", "notes"):
                if k in fields and fields[k] is not None:
                    payload[k] = fields[k]
            res = self.client.table("human_escalations").insert(payload).execute()
            return (res.data or [None])[0]
        except Exception as e:
            print(f"[Supabase] create_human_escalation Error: {e}")
            return None

    def update_human_escalation(self, escalation_id: str, fields: dict):
        """Patch an escalation row (transfer_state, status, notes, ...). Stamps updated_at."""
        if not self.client:
            return False
        try:
            payload = dict(fields or {})
            payload["updated_at"] = "now()"
            self.client.table("human_escalations").update(payload).eq("id", escalation_id).execute()
            return True
        except Exception as e:
            print(f"[Supabase] update_human_escalation Error: {e}")
            return False

    def get_human_escalations(self, user_id: str, status: str = None, limit: int = 100):
        """A tenant's escalations, NEWEST FIRST (an admin wants the live one on top)."""
        if not self.client:
            return []
        try:
            q = self.client.table("human_escalations").select("*").eq("user_id", user_id)
            if status:
                q = q.eq("status", status)
            res = q.order("created_at", desc=True).limit(limit).execute()
            return res.data or []
        except Exception as e:
            print(f"[Supabase] get_human_escalations Error: {e}")
            return []

    def get_human_escalation(self, escalation_id: str):
        """One escalation row by id, or None."""
        if not self.client:
            return None
        try:
            res = self.client.table("human_escalations").select("*") \
                .eq("id", escalation_id).limit(1).execute()
            return (res.data or [None])[0]
        except Exception as e:
            print(f"[Supabase] get_human_escalation Error: {e}")
            return None

    # Legacy stubs for removed features
    def get_app_integrations(self, user_id: str): return []
    def save_app_integration(self, **kwargs): return False
    def delete_app_integration(self, **kwargs): return False
    def get_inventory(self): return []
    def save_user_token(self, user_id: str, token_data: dict): return False
    def get_twilio_account(self, user_id: str): return None
    def save_twilio_account(self, **kwargs): return False
    def log_usage(self, **kwargs): return None
    def get_usage_stats(self, **kwargs): return {}
    def start_call(self, **kwargs): return None


# Global instance
supabase_adapter = SupabaseAdapter()
supabase = supabase_adapter.client

