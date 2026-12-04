"""Lifecycle and wiring for the referral connection background poll."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.config import settings
from app.services.referral_connection_service import ReferralConnectionService


def test_bonus_is_disabled_outside_days_only(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)

    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'legacy')
    assert ReferralConnectionService().is_enabled() is False

    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'levels')
    assert ReferralConnectionService().is_enabled() is False


def test_bonus_is_disabled_when_days_are_zero(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 0)

    assert ReferralConnectionService().is_enabled() is False


def test_bonus_is_enabled_in_days_only_with_positive_days(monkeypatch):
    monkeypatch.setattr(settings, 'REFERRAL_PROGRAM_ENABLED', True)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'days_only')
    monkeypatch.setattr(settings, 'REFERRAL_CONNECTION_BONUS_DAYS', 3)

    assert ReferralConnectionService().is_enabled() is True


@pytest.mark.asyncio
async def test_start_monitoring_runs_check_before_first_sleep(monkeypatch):
    service = ReferralConnectionService()
    monkeypatch.setattr(service, 'get_check_interval_seconds', lambda: 3600)
    calls: list[dict] = []

    async def fake_check(**kwargs):
        calls.append(kwargs)
        await service.stop()

    monkeypatch.setattr(service, 'run_pending_check', fake_check)

    await asyncio.wait_for(service.start_monitoring(), timeout=2)

    assert calls


@pytest.mark.asyncio
async def test_stop_wakes_sleeping_loop(monkeypatch):
    service = ReferralConnectionService()
    monkeypatch.setattr(service, 'get_check_interval_seconds', lambda: 3600)

    started = asyncio.Event()

    async def fake_check(**_kwargs):
        started.set()

    monkeypatch.setattr(service, 'run_pending_check', fake_check)

    task = asyncio.create_task(service.start_monitoring())
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0.05)

    await service.stop()

    await asyncio.wait_for(task, timeout=1)


def test_main_wires_the_referral_connection_poll():
    source = (Path(__file__).resolve().parents[2] / 'main.py').read_text(encoding='utf-8')

    assert 'referral_connection_service.set_bot(bot)' in source
    assert 'referral_connection_service.start_monitoring()' in source
    assert 'referral_connection_task = None' in source
    assert 'await referral_connection_service.stop()' in source
