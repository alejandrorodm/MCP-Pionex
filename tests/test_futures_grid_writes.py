"""Cambios sobre un grid de futuros en marcha: vista previa, puertas y payloads."""

import asyncio
import dataclasses
import json

import pytest
from pionex_python.internal.PionexExceptions import REST_Exception

from mcp_pionex import safety
from mcp_pionex.server import mcp
from mcp_pionex.tools import bots


class FakeBot:
    def __init__(self, trend="long", status="running", max_reduce=40):
        self.calls = []
        self.trend, self.status, self.max_reduce = trend, status, max_reduce
        self.fail_check = None

    def get_futures_grid_order(self, buOrderId):
        return {"data": {"buOrderId": buOrderId, "base": "SOL.PERP", "quote": "USDT",
                         "status": self.status,
                         "buOrderData": {"status": self.status, "trend": self.trend, "leverage": 3,
                                         "top": "200", "bottom": "100", "row": 20,
                                         "liquidationPrice": "60"}}}

    def adjust_futures_grid(self, **kw):
        self.calls.append(("adjust", kw))
        if self.fail_check:
            raise REST_Exception(self.fail_check)
        return {"result": True, "data": {"checkResult": True}}

    def reduce_futures_grid(self, **kw):
        self.calls.append(("reduce", kw))
        return {"result": True, "data": {"checkResult": True, "maxReduceNum": self.max_reduce,
                                         "reduceAmount": "1.5"}}

    def update_futures_grid_trigger(self, **kw):
        self.calls.append(("tpsl", kw))
        return {"result": True, "data": {"result": 0}}

    def writes(self):
        return [c for c in self.calls if not c[1].get("check")]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    bot = FakeBot()
    monkeypatch.setattr(bots, "bot_client", lambda: bot)
    monkeypatch.setattr(bots, "_live_price", lambda symbol: 150.0)
    monkeypatch.setattr(safety, "verify_symbol", lambda symbol, market_type="SPOT": None)
    monkeypatch.setattr(safety, "SETTINGS", dataclasses.replace(
        safety.SETTINGS, api_key="k", api_secret="s", bots_enabled=True, futures_enabled=True,
        max_order_notional=100.0, max_leverage=5, max_price_deviation_pct=5.0,
        audit_log=str(tmp_path / "audit.log")))
    return bot


def call(tool, **args):
    result = asyncio.run(mcp.call_tool(tool, args))
    content = getattr(result, "content", None) or result[0]
    return json.loads(content[0].text)


def confirm(prep):
    return call("confirm_action", confirmation_token=prep["data"]["confirmation_token"])


def test_prepare_only_checks_and_confirm_writes_once(fake):
    prep = call("prepare_adjust_futures_grid", bu_order_id="1", top="210", bottom="110", row=30)
    assert prep["ok"], prep
    assert fake.writes() == []
    assert confirm(prep)["ok"]
    assert not confirm(prep)["ok"]                       # token de un solo uso
    (_, sent), = fake.writes()
    assert sent["type"] == "adjust_params" and sent["keepInvestment"] is True
    assert (sent["top"], sent["bottom"], sent["row"]) == ("210", "110", 30)
    assert "quoteInvestment" not in sent


def test_invest_in_respects_notional_cap(fake):
    assert not call("prepare_invest_in_futures_grid", bu_order_id="1", quote_investment="101")["ok"]
    prep = call("prepare_invest_in_futures_grid", bu_order_id="1", quote_investment="50")
    assert confirm(prep)["ok"]
    (_, sent), = fake.writes()
    assert sent["type"] == "invest_in" and sent["quoteInvestment"] == 50.0


def test_reduce_translates_percent_of_max(fake):
    prep = call("prepare_reduce_futures_grid", bu_order_id="1", percent=25)
    assert prep["ok"], prep
    assert confirm(prep)["ok"]
    (_, sent), = fake.writes()
    assert sent["reduceNum"] == 10 and sent["openPrice"] == 150.0


def test_reduce_too_small_is_rejected(fake):
    fake.max_reduce = 3
    assert not call("prepare_reduce_futures_grid", bu_order_id="1", percent=10)["ok"]
    assert fake.writes() == []


def test_tpsl_set_and_clear(fake):
    prep = call("prepare_set_futures_grid_tpsl", bu_order_id="1", take_profit="180",
                clear_stop_loss=True)
    assert confirm(prep)["ok"]
    (_, sent), = fake.writes()
    assert sent["items"] == [{"type": "stop_profit", "stop_type": "price", "value": "180"},
                             {"type": "stop_loss", "stop_type": "price", "value": ""}]


@pytest.mark.parametrize("args", [
    {"take_profit": "140"},        # TP de un largo por debajo del precio
    {"stop_loss": "160"},          # SL por encima
    {"stop_loss": "55"},           # por debajo de la liquidación: no protege
    {},                            # nada que hacer
])
def test_tpsl_rejects_bad_levels(fake, args):
    assert not call("prepare_set_futures_grid_tpsl", bu_order_id="1", **args)["ok"]


def test_price_drift_blocks_execution(fake, monkeypatch):
    prep = call("prepare_reduce_futures_grid", bu_order_id="1", percent=50)
    monkeypatch.setattr(bots, "_live_price", lambda symbol: 180.0)
    assert not confirm(prep)["ok"]
    assert fake.writes() == []


def test_exchange_rejection_is_passed_through(fake):
    fake.fail_check = {"code": "BOT_INVALID_ARGUMENT", "message": "FORBIDDEN_COPY_BOT_SUBORDER"}
    res = call("prepare_invest_in_futures_grid", bu_order_id="1", quote_investment="10")
    assert not res["ok"] and "FORBIDDEN_COPY_BOT_SUBORDER" in res["error_message"]


@pytest.mark.parametrize("tool,args", [
    ("prepare_adjust_futures_grid", {"top": "210", "bottom": "110", "row": 30}),
    ("prepare_invest_in_futures_grid", {"quote_investment": "10"}),
    ("prepare_reduce_futures_grid", {"percent": 50}),
    ("prepare_set_futures_grid_tpsl", {"take_profit": "180"}),
])
def test_gates_closed_and_bot_not_running(fake, monkeypatch, tool, args):
    on = safety.SETTINGS
    monkeypatch.setattr(safety, "SETTINGS", dataclasses.replace(on, futures_enabled=False))
    assert not call(tool, bu_order_id="1", **args)["ok"]
    monkeypatch.setattr(safety, "SETTINGS", on)
    fake.status = "canceled"
    assert not call(tool, bu_order_id="1", **args)["ok"]
    assert fake.writes() == []


@pytest.mark.parametrize("tool,args,method,data", [
    ("prepare_reduce_futures_grid", {"percent": 50}, "reduce_futures_grid",
     {"checkResult": False, "reason": "REDUCE_TOO_MUCH"}),
    ("prepare_set_futures_grid_tpsl", {"stop_loss": "90"}, "update_futures_grid_trigger",
     {"result": 5}),
    ("prepare_set_futures_grid_tpsl", {"stop_loss": "90"}, "update_futures_grid_trigger",
     {"result": 1}),
])
def test_refusal_inside_data_is_not_success(fake, monkeypatch, tool, args, method, data):
    prep = call(tool, bu_order_id="1", **args)
    monkeypatch.setattr(fake, method, lambda **kw: {"result": True, "data": data})
    assert not confirm(prep)["ok"]


def test_tpsl_levels_are_rechecked_at_execution(fake, monkeypatch):
    prep = call("prepare_set_futures_grid_tpsl", bu_order_id="1", stop_loss="145")
    monkeypatch.setattr(bots, "_live_price", lambda symbol: 143.0)   # within the drift cap
    assert not confirm(prep)["ok"]
    assert fake.writes() == []


def test_zero_liquidation_price_falls_back_to_estimate(fake, monkeypatch):
    live = fake.get_futures_grid_order("1")["data"]
    live["buOrderData"].update(liquidationPrice="0", estimateLiquidationPriceDown="130")
    monkeypatch.setattr(fake, "get_futures_grid_order", lambda buOrderId: {"data": live})
    assert not call("prepare_set_futures_grid_tpsl", bu_order_id="1", stop_loss="120")["ok"]
