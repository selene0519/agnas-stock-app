from scripts import kis_kr_close, kr_close_paths, settle_lens_predictions_kr


def test_hydration_overlays_kis_and_keeps_public_files_untouched(tmp_path, monkeypatch):
    public = tmp_path / "public"
    private = tmp_path / "private"
    monkeypatch.setattr(kis_kr_close, "OHLCV_DIR", public)
    monkeypatch.setenv("MONE_PRIVATE_KR_OHLCV_DIR", str(private))
    files = {}
    for symbol in ("000100", "000200"):
        path = public / f"kr_{symbol}_daily.csv"
        rows = [
            {"date": day, "open": 10, "high": 12, "low": 9, "close": 11, "source": "NAVER"}
            for day in ("2026-11-13", "2026-11-16")
        ]
        kis_kr_close._write_csv(path, rows, kis_kr_close.COLUMNS)
        files[path] = path.read_bytes()
    monkeypatch.setattr(kis_kr_close, "load_batches", lambda _: iter([
        {"session": "2026-11-16", "bars": {"000100": [20, 22, 19, 21, 100, 2000]}},
    ]))
    assert kis_kr_close.hydrate("2026-11-16", private) == "2026-11-16"
    first = kis_kr_close._read_csv(kr_close_paths.close_path(public / "kr_000100_daily.csv"))
    assert [(row["date"], row["close"], row["source"]) for row in first] == [
        ("2026-11-13", "11", "NAVER"),
        ("2026-11-16", "21", kr_close_paths.KIS_CLOSE_SOURCE),
    ]
    missing = kis_kr_close._read_csv(kr_close_paths.close_path(public / "kr_000200_daily.csv"))
    assert [row["date"] for row in missing] == ["2026-11-13"]
    assert all(path.read_bytes() == original for path, original in files.items())
    assert kr_close_paths.close_path(public / "kr_KOSPI_daily.csv").parent == public
    assert kr_close_paths.close_path(public / "us_SPY_daily.csv").parent == public


def test_partial_private_download_cannot_settle_with_a_legacy_bar(tmp_path, monkeypatch):
    private = tmp_path / "private"
    public = tmp_path / "public"
    status = tmp_path / "reports" / "kr_close_ohlcv_refresh_status.json"
    status.parent.mkdir()
    status.write_text('{"firstKisSession": "2026-11-13"}', encoding="utf-8")
    monkeypatch.setattr(kis_kr_close, "REPO", tmp_path)
    monkeypatch.setattr(kis_kr_close, "OHLCV_DIR", public)
    public_file = public / "kr_000100_daily.csv"
    kis_kr_close._write_csv(public_file, [{"date": "2026-11-13", "close": 99}], kis_kr_close.COLUMNS)

    def broken_pages(_):
        yield {"session": "2026-11-16", "bars": {"000100": [20, 22, 19, 21, 100, 2000]}}
        raise RuntimeError("second page failed")

    monkeypatch.setattr(kis_kr_close, "load_batches", broken_pages)
    assert kis_kr_close.hydrate("2026-11-16", private) == "2026-11-13"
    assert kis_kr_close._read_csv(private / public_file.name) == []


def test_lens_expiry_uses_close_and_waits_for_missing_session(monkeypatch):
    monkeypatch.setenv("MONE_PRIVATE_KR_START", "2026-11-16")
    trade = {"symbol": "000100", "captureDate": "2026-11-13", "validationWindowDays": 2,
             "entry": 100, "stop": 90, "target": 110}
    bars = [("2026-11-16", 100, 106, 98, 104), ("2026-11-18", 104, 108, 99, 107)]
    monkeypatch.setattr(settle_lens_predictions_kr, "load_ohlcv", lambda _: bars)
    assert settle_lens_predictions_kr.settle_one(trade)[0] is False
    bars[1] = ("2026-11-17", 104, 108, 99, 107)
    assert settle_lens_predictions_kr.settle_one(trade) == (True, 7, 6.5, "WIN", 2, "2026-11-17")


def test_kis_parser_requires_exact_session_and_valid_ohlc(monkeypatch):
    class Response:
        status_code = 200

        def json(self):
            return {"rt_cd": "0", "output2": [
                {"stck_bsop_date": "20261113", "stck_oprc": "10", "stck_hgpr": "12", "stck_lwpr": "9",
                 "stck_clpr": "11", "acml_vol": "100", "acml_tr_pbmn": "1100"},
                {"stck_bsop_date": "20261116", "stck_oprc": "10", "stck_hgpr": "10", "stck_lwpr": "9",
                 "stck_clpr": "11", "acml_vol": "100", "acml_tr_pbmn": "1100"},
            ]}

    class Session:
        def get(self, url, *, params, **kwargs):
            assert params["FID_COND_MRKT_DIV_CODE"] == "J"
            assert params["FID_ORG_ADJ_PRC"] == "1"
            return Response()

    monkeypatch.setattr(kis_kr_close.time, "sleep", lambda _: None)
    client = object.__new__(kis_kr_close.KISDaily)
    client.http, client.headers, client.base, client.next_request = Session(), {}, "https://example.test", 0
    assert client.fetch("000100", "2026-11-16") is None
    assert client.fetch("000100", "2026-11-13") == [10, 12, 9, 11, 100, 1100]
