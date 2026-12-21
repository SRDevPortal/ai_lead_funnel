"""Dedicated per-site timer for benches with a disabled or minute-only scheduler."""
import sys
import time
import frappe


def serve(site):
    repair_at = 0
    while True:
        now = time.monotonic()
        try:
            frappe.init(site=site, sites_path=".")
            frappe.connect()
            from . import core, dispatch, phone_routes
            s = core.settings()
            run_queue = s.enabled and not phone_routes.inbound_only(s)
            if now >= repair_at:
                dispatch.repair()
                repair_at = now + 60
            elif run_queue:
                dispatch.pump()
            frappe.db.commit()
            # No remote health polling. Only live work needs sub-minute timing.
            delay = 1 if run_queue and not s.paused else 15
        except Exception as error:
            # Never include customer data or credentials in service logs.
            print("Funnel timer error", type(error).__name__, flush=True)
            delay = 15
        finally:
            frappe.destroy()
        time.sleep(max(0.25, delay - (time.monotonic() - now)))


if __name__ == "__main__":
    serve(sys.argv[1])
