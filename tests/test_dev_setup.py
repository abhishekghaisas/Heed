import importlib.util
import pathlib

import pytest
from sqlalchemy import select

from heed.db import Device, Person, RingAccount

spec = importlib.util.spec_from_file_location("dev_setup", pathlib.Path(__file__).resolve().parent.parent / "tools" / "dev_setup.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_assigns_every_present_device_to_one_person_with_a_log_channel(app2, world):
    with app2.state.SessionLocal() as db:
        db.get(Device, world["device"]).person_id = None
        db.add(Device(ring_account_pk=world["acct"], device_id="dev-extra", label="Doorbell"))
        db.commit()
        r = mod.setup(db, name="Ana", caregiver_phone="+15557770000", cooldown=3)
        assert r["person"] == "Ana" and len(r["devices"]) == 2
        ana = db.scalar(select(Person).where(Person.name == "Ana"))
        assert all(d.person_id == ana.id and d.cooldown_s == 3 and d.alerts_enabled for d in db.scalars(select(Device)))
        assert '"log"' in ana.channels
        mod.setup(db, name="Ana")                      # idempotent: no second person
        assert len(db.scalars(select(Person).where(Person.name == "Ana")).all()) == 1


def test_refuses_when_nothing_is_linked_yet(app2):
    with app2.state.SessionLocal() as db:
        with pytest.raises(SystemExit):
            mod.setup(db)