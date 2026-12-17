from datetime import datetime, timedelta, time
from types import SimpleNamespace
import unittest
from ai_lead_funnel import policy

class Rules(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,16,23,30)
        self.s=SimpleNamespace(window_start=timedelta(hours=10),window_end="20:00:00")

    def test_initial_any_time(self):
        for hour in range(24):
            self.assertTrue(policy.allowed_now(self.now.replace(hour=hour),self.s))

    def test_no_catch_up_dials(self):
        last=self.now
        for day in range(17,21):
            next_slot=policy.next_slot(last,self.s,last)
            self.assertEqual(next_slot,datetime(2026,12,day,10))
            self.assertFalse(policy.allowed_now(next_slot,self.s,next_slot))
            last=next_slot
        now=datetime(2026,12,24,19,59,59)
        self.assertTrue(policy.allowed_now(now,self.s,last))
        self.assertFalse(policy.allowed_now(now+timedelta(seconds=1),self.s,last))

    def test_scheduled_callback(self):
        promise=datetime(2026,12,21,15,15)
        self.assertEqual(policy.next_slot(self.now,self.s,self.now,promise),promise)
        self.assertEqual(policy.next_slot(self.now,self.s,self.now,promise.replace(hour=21)),
                         datetime(2026,12,22,10))

    def test_earliest_and_latest(self):
        for minute in range(1440):
            at=datetime(2026,12,17)+timedelta(minutes=minute)
            self.assertEqual(policy.allowed_now(at,self.s,self.now),600<=minute<1200)

    def test_terminal(self):
        for key in ("converted","vobiz_do_not_call","sr_duplicate_of","sr_is_archived"):
            self.assertTrue(policy.terminal({key:1}))
        for status in ("Junk","Converted","Existing Patient","Order Placed","Do Not Call","Human review needed"):
            self.assertTrue(policy.terminal({"status":status}))
        self.assertFalse(policy.terminal({"status":"Follow up"}))

    def test_signatures(self):
        raw=b'{"type":"preflight"}'
        ts="1797426000"
        sig=policy.signature("test",ts,raw)
        self.assertTrue(policy.authenticated("test",ts,raw,sig,int(ts)))
        self.assertFalse(policy.authenticated("test",ts,raw+b" ",sig,int(ts)))
        self.assertFalse(policy.authenticated("test",ts,raw,sig,int(ts)+301))

if __name__=="__main__":
    unittest.main()
