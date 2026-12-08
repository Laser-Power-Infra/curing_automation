from datetime import datetime

from auto_ocr import rows
from auto_ocr.extract import Drum, Extraction

def photo(**read) -> Extraction:
    """An Extraction with every field the photo did not show left empty."""
    blank = {name: None for name in Extraction.model_fields}
    blank |= dict.fromkeys(["page_date", "lot_no", "product", "in_time", "temp90", "off", "fuel", "drum_no", "event"], "")
    return Extraction(**{**blank, "drums": [], "uncertain": [], **read})


PAGE = dict(
    kind="curing_log",
    page_date="2026-11-20",
    lot_no="477",
    tank_no=1,
    product="3C X 300 SQMM 33KV (N)",
    in_time="01:53",
    hours=32,
    drums=[Drum(drum_no="914-L", lengths_m=[2020, 507])],
)


def test_photo_time_from_whatsapp_name():
    name = "WhatsApp Image 2026-11-20 at 11.24.23 AM.jpeg"
    assert rows.photo_time(name) == datetime(2026, 11, 20, 11, 24, 23)
    assert rows.photo_time("IMG_001.jpg") is None


def test_curing_row_matches_sheet_row_for_lot_477():
    full = photo(**PAGE, temp90="2026-11-20 08:30", off="2026-11-21 16:30")
    assert rows.curing_rows(full) == [
        {
            "Lot No": "477",
            "Core Production Date": "20-Nov-26",
            "Product": "3C X 300 SQMM 33KV (N)",
            "Core Drum No": "914",
            "Length (m)": "2527",
            "Chamber / Tank": "Water Tank 1",
            "Curing Start Date": "20-Nov-26",
            "Curing Start Time": "1:53 am",
        }
    ]


def test_one_row_per_drum():
    two = photo(**{**PAGE, "drums": [Drum(drum_no="913", lengths_m=[508]), Drum(drum_no="877", lengths_m=[1010])]})
    assert [(r["Core Drum No"], r["Length (m)"]) for r in rows.curing_rows(two)] == [("913", "508"), ("877", "1010")]


def test_boiler_row_matches_sheet():
    x = photo(kind="boiler_temp", temp_1=71, temp_2=91, temp_3=91)
    assert list(rows.boiler_row(x, datetime(2026, 11, 20, 3, 7, 47)).values()) == [
        "20-Nov-26", "3:07 am", "Night", "71", "91", "91", "", "",
    ]
    assert rows.boiler_row(x, datetime(2026, 11, 20, 11, 24))["Reading (Morning / Afternoon / Night)"] == "Morning"
    assert rows.boiler_row(x, datetime(2026, 11, 20, 17, 47))["Reading (Morning / Afternoon / Night)"] == "Afternoon"


def test_tank_sign():
    x = photo(kind="tank_sign", drum_no="914", tank_no=1, fuel="Wood", event="IN")
    assert rows.tank_record(x, datetime(2026, 11, 20, 1, 53, 36)) == {
        "Event": "IN",
        "Date": "20-Nov-26",
        "Time": "1:53 am",
        "Core Drum No": "914",
        "Chamber / Tank": "Water Tank 1",
        "Boiler Running On (Diesel / Wood)": "Wood",
    }


def test_values_outside_the_dropdowns_are_left_blank_and_reported():
    page = photo(**{**PAGE, "product": "300 SQMM 33KV", "tank_no": 4})
    row = rows.curing_rows(page)[0]
    assert (row["Product"], row["Chamber / Tank"]) == ("", "")
    assert len(page.uncertain) == 2

    # the Product Master spelling (with its trailing space) is what gets written
    assert rows.curing_rows(photo(**{**PAGE, "product": "1C X 630 SQMM 33 KV (N)"}))[0]["Product"] == "1C X 630 SQMM 33 KV (N) "

    panel = photo(kind="boiler_temp", temp_1=941, temp_2=95, temp_3=93)
    assert list(rows.boiler_row(panel, datetime(2026, 11, 20, 11, 24)).values())[3:6] == ["", "95", "93"]
    assert len(panel.uncertain) == 1


def test_dates_are_the_send_day_not_the_page_date():
    # lot 496: the date was cut off and read as 10-Jan; the photo was sent 30-Nov
    x = photo(**{**PAGE, "page_date": "2026-01-10", "in_time": "15:00"})
    row = rows.curing_rows(x, datetime(2026, 11, 30, 16, 30))[0]
    assert (row["Core Production Date"], row["Curing Start Date"], row["Curing Start Time"]) == ("30-Nov-26", "30-Nov-26", "3:00 pm")
    assert (row["Lot No"], row["Length (m)"]) == ("477", "2527")
    # a readable but older page date, and a date written with the In time, are not used either
    x = photo(**{**PAGE, "page_date": "2026-12-05", "in_time": "2026-12-05 15:00"})
    row = rows.curing_rows(x, datetime(2026, 12, 7, 16, 30))[0]
    assert (row["Core Production Date"], row["Curing Start Date"], row["Curing Start Time"]) == ("07-Dec-26", "07-Dec-26", "3:00 pm")


def test_start_after_send_time_is_left_blank():
    # lot 499: In time read as 6:00 am, the photo was sent at 1:12 am the same day
    x = photo(**{**PAGE, "page_date": "2026-12-01", "in_time": "2026-12-02 06:00"})
    row = rows.curing_rows(x, datetime(2026, 12, 2, 1, 12))[0]
    assert (row["Core Production Date"], row["Curing Start Date"], row["Curing Start Time"]) == ("02-Dec-26", "", "")
    assert "6:00 am" in x.uncertain[0]
    ok = photo(**{**PAGE, "page_date": "2026-12-01", "in_time": "2026-12-02 01:00"})
    assert rows.curing_rows(ok, datetime(2026, 12, 2, 1, 12))[0]["Curing Start Time"] == "1:00 am"
