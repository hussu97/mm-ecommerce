from aggregator_bootstrap.keeta_pull import (
    build_keeta_choice_group_payload,
    with_keeta_translations,
)


def test_choice_group_payload_prices_and_sold_out():
    body = build_keeta_choice_group_payload(
        1644170195,
        {
            "name": "Your Choice of Size",
            "name_ar": "اختيارك للحجم",
            "min": 1,
            "max": 1,
            "options": [
                {
                    "name": "250 grams",
                    "name_ar": "250 غرام",
                    "price": "45",
                    "sold_out": False,
                },
                {
                    "name": "750 grams",
                    "name_ar": "750 غرام",
                    "price": "105",
                    "sold_out": True,
                },
            ],
        },
    )
    assert body["shopId"] == 1644170195 and body["currencyCode"] == "AED"
    assert (body["minNumber"], body["maxNumber"]) == (1, 1)
    assert body["nameTranslation"] == "اختيارك للحجم"
    skus = body["choiceGroupSkuList"]
    assert [(s["name"], s["price"], s["status"]) for s in skus] == [
        ("250 grams", "45", 1),
        ("750 grams", "105", 0),
    ]
    assert all(s["id"] == 0 and s["targetLanguageType"] == "ar" for s in skus)


def test_translations_overlay():
    out = with_keeta_translations(
        {"name": "Lotus Cookie Melt"},
        name_ar="كوكيز لوتس ميلت",
        description="Warm",
        description_ar="دافئ",
    )
    assert out["nameTranslation"] == "كوكيز لوتس ميلت"
    assert out["description"] == "Warm" and out["descriptionTranslation"] == "دافئ"
    assert out["descTargetLanguageType"] == "ar" and out["targetLanguageType"] == "ar"


def test_group_signature_matches_live_group_across_price_formats():
    from aggregator_bootstrap.keeta_pull import keeta_group_signature

    mm = {
        "name": "Your Choice of Size",
        "options": [
            {"name": "250 grams", "price": "45.00"},
            {"name": "500 grams", "price": "75.00"},
        ],
    }
    live = {
        "name": "Your Choice of Size",
        "choiceGroupSkuList": [
            {"name": "250 grams", "price": "45"},
            {"name": "500 grams", "price": "75"},
        ],
    }
    assert keeta_group_signature(mm) == keeta_group_signature(live)
    live["choiceGroupSkuList"][1]["price"] = "79"
    assert keeta_group_signature(mm) != keeta_group_signature(live)
