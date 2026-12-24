"""DEV ONLY. After a Ring link (emulator or real), give the linked caregiver a person and assign every device to them,
so webhook events create alerts you can watch in the worker log.

    python tools/dev_setup.py                       # person "Maria" with a log-only channel; device cooldown 5 s
    python tools/dev_setup.py --name Maria --caregiver-phone +15551230000 --cooldown 5

Uses your .env and database. The "log" channel prints alerts in the worker terminal instead of sending anything.
Run it AFTER the link and the device_added events have arrived (check the trace), and re-run after adding devices.
"""
import argparse
import json
import pathlib
import sys

from sqlalchemy import select

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from heed.db import Device, Person, RingAccount, User  # noqa: E402


def setup(db, name="Maria", caregiver_phone=None, cooldown=5) -> dict:
    acct = db.scalar(select(RingAccount).where(RingAccount.status == "claimed").order_by(RingAccount.id.desc()))
    if acct is None or acct.user_id is None:
        raise SystemExit("no claimed Ring account yet: finish linking first (check staging_trace.jsonl)")
    user = db.get(User, acct.user_id)
    if caregiver_phone:
        user.phone = caregiver_phone
    person = db.scalar(select(Person).where(Person.user_id == user.id, Person.name == name))
    if person is None:
        person = Person(user_id=user.id, name=name, ack_timeout_s=60, max_repeats=1,
                        channels=json.dumps([{"type": "log", "to": "+15550000000", "label": "worker log"}]))
        db.add(person)
        db.flush()
    devices = db.scalars(select(Device).where(Device.ring_account_pk == acct.id, Device.present.is_(True))).all()
    for d in devices:
        d.person_id, d.alerts_enabled, d.cooldown_s = person.id, True, cooldown
    db.commit()
    return {"caregiver": user.email, "person": person.name, "devices": [d.label or d.device_id[-8:] for d in devices]}


if __name__ == "__main__":
    from heed.config import get_settings
    from heed.db import make_engine, make_session_factory

    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="Maria")
    ap.add_argument("--caregiver-phone")
    ap.add_argument("--cooldown", type=int, default=5)
    a = ap.parse_args()
    with make_session_factory(make_engine(get_settings().database_url))() as session:
        r = setup(session, a.name, a.caregiver_phone, a.cooldown)
    print(f"caregiver {r['caregiver']}: person {r['person']}, {len(r['devices'])} device(s) assigned: {r['devices']}")