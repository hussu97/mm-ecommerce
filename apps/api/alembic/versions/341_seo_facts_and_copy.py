"""Copy that stated facts the shop had changed, and product text that was wrong.

What the site says is what Google and the AI assistants repeat, and a check
of the live pages against the live rows found them apart:

* Delivery. The FAQ, the home page and the About page promised free delivery
  anywhere in Sharjah city. The map charges AED 10 in most of it, free from 50 or
  75. The fees left the copy altogether: the FAQ page now writes them out from
  `GET /delivery/coverage`, so the map is the only place they are kept.
* Phone. The console's contact page has one number; the FAQ, four posts and the
  privacy policy had the older one. Copy now links to the contact page, and the
  privacy policy states the same number as it. The Arabic copies had been typed
  with their digit groups reversed so that they *looked* right, which is a wrong
  number to anything that reads rather than looks.
* The Arabic contact page put the shop in Dubai, and both had the late opening
  on the wrong day.
* Product descriptions. Raspberry coulis had been translated as raspberry
  "cholesterol", "chewy" was "rubbery", and there were three English typos. The
  nine mix boxes were described as "Box of 9 Mix Cookies".
* Blog posts link to the pages they talk about. None did.

**Guarded, per convention 7.** Every write matches the current value, taken from
production while this was written: the whole value for CMS and product text, the
sentence being replaced for a post body. Edited since, it matches nothing.

* Handwritten notes. The FAQ and a post said they were free; the menu sells the
  card for AED 5, and customers buy it. The copy now points at the card.

**Names are also keys.** Marketplace lines are matched to products by name, in
English and then Arabic (`promote.py`), so:

* `products.name` is not touched, though "Lemon Rasberry Cake Slice" is misspelt.
  Every portal lists it under that spelling, and the menu comparison would read
  the corrected one as an item to add beside an item to delete. The website reads
  the right spelling from `translations.en.name`, which no matcher looks at.
* Two Arabic names are corrected, and the old ones become approved
  `external_item_map` rows on every marketplace, the place the matcher looks
  first. An order that still arrives under the old name finds its product.

Revision ID: 341_seo_facts_and_copy
Revises: 340_loyalty_program
Create Date: 2027-01-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "341_seo_facts_and_copy"
down_revision: Union[str, None] = "340_loyalty_program"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# ruff: noqa: E501 (copy is easier to check against the site on one line)

#: (page, locale, path, what production serves today, what to write).
CMS: list[tuple[str, str, str, str, str]] = [
    (
        "home",
        "en",
        "seo,description",
        "Fudgy brownies, cookies, cookie melts and cakes — baked to order in Sharjah, delivered across the UAE. Free delivery in Sharjah city.",
        "Fudgy brownies, cookies, cookie melts and cakes — baked to order in Sharjah, delivered across the UAE. Free pickup in Sharjah and Dubai.",
    ),
    (
        "home",
        "ar",
        "seo,description",
        "براوني طري وكوكيز وكوكي ملت وكيك، تُخبز عند الطلب في مطبخنا بالشارقة وتُوصَّل إلى دبي وعجمان وكل الإمارات. توصيل مجاني داخل مدينة الشارقة، والاستلام مجاني.",
        "براوني طري وكوكيز وكوكي ملت وكيك، تُخبز عند الطلب في مطبخنا بالشارقة وتُوصَّل إلى دبي وعجمان وكل الإمارات. والاستلام مجاني من الشارقة ودبي.",
    ),
    (
        "about",
        "en",
        "values,3,description",
        "Dubai, Sharjah, Ajman, Abu Dhabi, Al Ain, RAK, Fujairah, Umm Al Quwain. Free in Sharjah city, and from AED 75 in selected areas.",
        "Dubai, Sharjah, Ajman, Abu Dhabi, Al Ain, RAK, Fujairah, Umm Al Quwain. The checkout shows the fee, and the basket that makes it free, before you pay.",
    ),
    (
        "about",
        "ar",
        "values,3,description",
        "دبي، الشارقة، عجمان، أبوظبي، العين، رأس الخيمة، الفجيرة، أم القيوين. مجاناً داخل مدينة الشارقة، ومن 75 درهماً في مناطق مختارة.",
        "دبي، الشارقة، عجمان، أبوظبي، العين، رأس الخيمة، الفجيرة، أم القيوين. تظهر لك رسوم التوصيل، وقيمة الطلب التي تجعلها مجانية، قبل الدفع.",
    ),
    (
        "faq",
        "en",
        "items,0,answer",
        "All seven emirates — Dubai, Sharjah, Ajman, Abu Dhabi, Al Ain, Ras Al Khaimah, Fujairah and Umm Al Quwain. The delivery fee is worked out from your address at checkout, and it's free in Sharjah city at any basket size, and from AED 75 in the Dubai, Ajman and Umm Al Quwain city areas. Pickup from Sharjah is free.",
        "All seven emirates — Dubai, Sharjah, Ajman, Abu Dhabi, Al Ain, Ras Al Khaimah, Fujairah and Umm Al Quwain. The fee depends on your address, and you see it at checkout before you pay. Most areas are free above a minimum basket, and pickup in Sharjah or Dubai is always free.",
    ),
    (
        "faq",
        "ar",
        "items,0,answer",
        "إلى الإمارات السبع جميعها — دبي والشارقة وعجمان وأبوظبي والعين ورأس الخيمة والفجيرة وأم القيوين. تُحتسب رسوم التوصيل من عنوانك عند إتمام الطلب، وهي مجانية داخل مدينة الشارقة مهما كان حجم الطلب، ومن 75 درهماً في مناطق دبي وعجمان وأم القيوين. والاستلام من الشارقة مجاني.",
        "إلى الإمارات السبع جميعها — دبي والشارقة وعجمان وأبوظبي والعين ورأس الخيمة والفجيرة وأم القيوين. تعتمد الرسوم على عنوانك، وتراها عند إتمام الطلب قبل الدفع. التوصيل مجاني في معظم المناطق عند بلوغ حد أدنى للطلب، والاستلام من الشارقة أو دبي مجاني دائماً.",
    ),
    (
        "faq",
        "en",
        "items,1,answer",
        "Yes — Dubai, Sharjah and Ajman are the daily runs. Abu Dhabi, Al Ain, Ras Al Khaimah, Fujairah and Umm Al Quwain go out on planned runs, and the checkout shows you which days are open for your address.",
        "Yes, every day. Dubai, Sharjah, Ajman, Umm Al Quwain and Ras Al Khaimah can be delivered the same day when a slot is open. Abu Dhabi, Al Ain and Fujairah arrive the next day. The checkout shows the times open for your address.",
    ),
    (
        "faq",
        "ar",
        "items,1,answer",
        "نعم — دبي والشارقة وعجمان يومياً. أما أبوظبي والعين ورأس الخيمة والفجيرة وأم القيوين فتخرج ضمن جولات مجدولة، وصفحة الدفع تعرض الأيام المتاحة لعنوانك.",
        "نعم، يومياً. يمكن التوصيل في اليوم نفسه إلى دبي والشارقة وعجمان وأم القيوين ورأس الخيمة حسب المواعيد المتاحة. أما أبوظبي والعين والفجيرة فيصلها الطلب في اليوم التالي. وتعرض صفحة الدفع المواعيد المتاحة لعنوانك.",
    ),
    (
        "faq",
        "en",
        "items,2,answer",
        "Sometimes. Everything is baked to order, so it depends what's already in the oven that day. Put your address in at checkout and you'll see the slots that are genuinely open. If none of them work, message us on WhatsApp on +971 50 368 7757 and we'll tell you straight away what's possible.",
        "Sometimes. Everything is baked to order, so it depends what's already in the oven that day. Put your address in at checkout and you'll see the slots that are genuinely open. If none of them work, [message us on WhatsApp](/contact) and we'll tell you straight away what's possible.",
    ),
    (
        "faq",
        "ar",
        "items,2,answer",
        "أحياناً. كل شيء يُخبز عند الطلب، فالأمر يعتمد على ما هو داخل الفرن ذلك اليوم. أدخل عنوانك عند الدفع لترى المواعيد المتاحة فعلاً. وإن لم يناسبك شيء، راسلنا على واتساب 7757 368 50 971+ ونخبرك فوراً بما يمكن عمله.",
        "أحياناً. كل شيء يُخبز عند الطلب، فالأمر يعتمد على ما هو داخل الفرن ذلك اليوم. أدخل عنوانك عند الدفع لترى المواعيد المتاحة فعلاً. وإن لم يناسبك شيء، [راسلنا على واتساب](/contact) ونخبرك فوراً بما يمكن عمله.",
    ),
    (
        "faq",
        "en",
        "items,3,answer",
        "It depends where you are — the checkout quotes it from your pin, so you see the real number before you pay. Sharjah city is free at any basket size; the Dubai, Ajman and Umm Al Quwain city areas are free from AED 75; Ras Al Khaimah city from AED 100; everywhere else from AED 200, and collecting from Sharjah costs nothing.",
        "It depends on your address. Put your pin in at checkout and you see the fee, and the basket that makes it free, before you pay. Collecting from Sharjah or Dubai costs nothing.",
    ),
    (
        "faq",
        "ar",
        "items,3,answer",
        "تعتمد على موقعك — تُحتسب من موقعك على الخريطة عند الدفع، فترى الرقم الحقيقي قبل السداد. التوصيل مجاني داخل مدينة الشارقة مهما كان حجم الطلب؛ ومن 75 درهماً في مناطق دبي وعجمان وأم القيوين؛ ومن 100 درهم في مدينة رأس الخيمة؛ ومن 200 درهم في بقية الإمارات، والاستلام من الشارقة بلا رسوم.",
        "تعتمد على عنوانك. حدّد موقعك عند إتمام الطلب لترى الرسوم، وقيمة الطلب التي تجعلها مجانية، قبل الدفع. والاستلام من الشارقة أو دبي بلا رسوم.",
    ),
    (
        "contact",
        "ar",
        "info,location",
        "دبي، الإمارات",
        "الشارقة، الإمارات",
    ),
    (
        "contact",
        "ar",
        "seo,description",
        "راسل ملتنج مومنتس على واتساب 3052 554 55 971+ لطلب الكيك المخصص وعلب الحلويات وهدايا الشركات. مقرّنا في الشارقة، ونوصّل إلى دبي وعجمان وأنحاء الإمارات.",
        "راسل ملتنج مومنتس على واتساب لطلب الكيك المخصص وعلب الحلويات وهدايا الشركات، وتجد هنا عنواننا وأوقات العمل. مقرّنا في الشارقة، ونوصّل إلى دبي وكل الإمارات.",
    ),
    (
        "contact",
        "en",
        "info,hours_detail",
        "Sat – Sun: 8 AM – 11:30 PM",
        "Sat – Thu: 8 AM – 11:30 PM, Fri: 3 PM – 11:30 PM",
    ),
    (
        "contact",
        "ar",
        "info,hours_detail",
        "السبت – الأحد: 8:00 صباحاً – 11:30 مساءً",
        "السبت – الخميس: 8:00 صباحاً – 11:30 مساءً، الجمعة: 3:00 مساءً – 11:30 مساءً",
    ),
    (
        "home",
        "en",
        "usps,items,3,label",
        "Gift boxes with a handwritten note",
        "Handwritten gift note cards",
    ),
    (
        "home",
        "ar",
        "usps,items,3,label",
        "علب هدايا مع بطاقة بخط اليد",
        "بطاقات إهداء بخط اليد",
    ),
    (
        "faq",
        "en",
        "items,17,answer",
        "Yes. Add a note at checkout or tell us on WhatsApp, and we'll write it out by hand and pack the box for gifting. No extra charge, and the price doesn't go in the box.",
        "Yes. Add a [gift note card](/extras/gift-note-card) and put your message in the order notes, and we'll write it out by hand. The price doesn't go in the box.",
    ),
    (
        "faq",
        "ar",
        "items,17,answer",
        "نعم. أضف ملاحظة عند الدفع أو أخبرنا على واتساب، فنكتبها بخط اليد ونغلّف العلبة للإهداء. بلا رسوم إضافية، ولا يوضع السعر داخل العلبة.",
        "نعم. أضف [بطاقة إهداء](/extras/gift-note-card) واكتب رسالتك في ملاحظات الطلب، فنكتبها لك بخط اليد. ولا يوضع السعر داخل العلبة.",
    ),
    (
        "privacy",
        "en",
        "contact,phone",
        "+971 50 368 7757",
        "+971 55 554 3052",
    ),
    (
        "privacy",
        "ar",
        "contact,phone",
        "+971 50 368 7757",
        "+971 55 554 3052",
    ),
]

#: (post, locale, sentence in the body today, what to write).
BLOG: list[tuple[str, str, str, str]] = [
    (
        "eid-and-ramadan-dessert-boxes",
        "en",
        "Message us on WhatsApp at +971 50 368 7757 to plan an Eid or Ramadan order.",
        "[Message us on WhatsApp](/contact) to plan an Eid or Ramadan order, or start with the [mix boxes](/mix-boxes).",
    ),
    (
        "eid-and-ramadan-dessert-boxes",
        "ar",
        "راسلنا على واتساب 7757 368 50 971+ لترتيب طلب العيد أو رمضان.",
        "[راسلنا على واتساب](/contact) لترتيب طلب العيد أو رمضان، أو ابدأ من [الصناديق المشكّلة](/mix-boxes).",
    ),
    (
        "eid-and-ramadan-dessert-boxes",
        "en",
        "Handwritten notes are included, no charge, and the price never goes in the box.",
        "Add a [gift note card](/extras/gift-note-card) and we write your message by hand. The price never goes in the box.",
    ),
    (
        "eid-and-ramadan-dessert-boxes",
        "ar",
        "والبطاقات المكتوبة بخط اليد مشمولة بلا رسوم، ولا يوضع السعر في العلبة أبداً.",
        "وأضف [بطاقة إهداء](/extras/gift-note-card) لنكتب رسالتك بخط اليد. ولا يوضع السعر في العلبة أبداً.",
    ),
    (
        "dessert-delivery-across-the-uae",
        "en",
        "Add a note at checkout and we'll write it by hand.",
        "Add a [gift note card](/extras/gift-note-card) and we'll write your message by hand.",
    ),
    (
        "dessert-delivery-across-the-uae",
        "ar",
        "أضف ملاحظة عند الدفع ونكتبها بخط اليد.",
        "أضف [بطاقة إهداء](/extras/gift-note-card) ونكتب رسالتك بخط اليد.",
    ),
    (
        "eggless-baking-what-changes",
        "en",
        "There's an eggless category on the menu",
        "There's an [eggless category](/eggless) on the menu",
    ),
    (
        "eggless-baking-what-changes",
        "ar",
        "توجد فئة خالية من البيض في القائمة",
        "توجد [فئة خالية من البيض](/eggless) في القائمة",
    ),
    (
        "dessert-delivery-dubai-what-travels-well",
        "en",
        "you don't want to think about it, order brownies.",
        "you don't want to think about it, order [brownies](/brownies).",
    ),
    (
        "dessert-delivery-dubai-what-travels-well",
        "ar",
        "ولا تريد التفكير، اطلب براوني.",
        "ولا تريد التفكير، اطلب [براوني](/brownies).",
    ),
    (
        "dessert-delivery-dubai-what-travels-well",
        "en",
        "Mix boxes work well because",
        "[Mix boxes](/mix-boxes) work well because",
    ),
    (
        "dessert-delivery-dubai-what-travels-well",
        "ar",
        "والصناديق المشكّلة ممتازة",
        "و[الصناديق المشكّلة](/mix-boxes) ممتازة",
    ),
    (
        "dessert-delivery-dubai-what-travels-well",
        "en",
        "The fee is calculated from your address at checkout, and it's free over AED 200.",
        "The fee is calculated from your address at checkout, and most areas are free above a minimum basket. The [FAQ](/faq) lists the fees by emirate.",
    ),
    (
        "dessert-delivery-dubai-what-travels-well",
        "ar",
        "تُحتسب الرسوم من عنوانك عند الدفع، وهي مجانية فوق 200 درهم.",
        "تُحتسب الرسوم من عنوانك عند الدفع، والتوصيل مجاني في معظم المناطق عند بلوغ حد أدنى للطلب. تجد الرسوم حسب الإمارة في [الأسئلة الشائعة](/faq).",
    ),
    (
        "birthday-and-corporate-orders",
        "en",
        "WhatsApp, on +971 50 368 7757, or the contact form.",
        "[WhatsApp, or the contact page](/contact).",
    ),
    (
        "birthday-and-corporate-orders",
        "ar",
        "واتساب على 7757 368 50 971+، أو نموذج التواصل.",
        "[واتساب، أو صفحة التواصل](/contact).",
    ),
    (
        "the-art-of-the-perfect-brownie",
        "en",
        "Every tray that leaves this kitchen",
        "Every tray of [brownies](/brownies) that leaves this kitchen",
    ),
    (
        "the-art-of-the-perfect-brownie",
        "ar",
        "كل صينية تخرج من هذا المطبخ",
        "كل صينية [براوني](/brownies) تخرج من هذا المطبخ",
    ),
    (
        "why-we-use-premium-ingredients",
        "en",
        "All of this is why a brownie here isn't",
        "All of this is why [a brownie here](/brownies) isn't",
    ),
    (
        "why-we-use-premium-ingredients",
        "ar",
        "ولهذا كله، البراوني هنا ليس",
        "ولهذا كله، [البراوني هنا](/brownies) ليس",
    ),
    (
        "dessert-delivery-across-the-uae",
        "en",
        "Dubai, Sharjah and Ajman are close enough for daily runs. Abu Dhabi, Al Ain, Ras Al Khaimah, Fujairah and Umm Al Quwain go out on planned runs",
        "Dubai, Sharjah, Ajman, Umm Al Quwain and Ras Al Khaimah are close enough for daily runs. Abu Dhabi, Al Ain and Fujairah go out on planned runs",
    ),
    (
        "dessert-delivery-across-the-uae",
        "ar",
        "دبي والشارقة وعجمان قريبة بما يكفي لجولات يومية. وأبوظبي والعين ورأس الخيمة والفجيرة وأم القيوين ضمن جولات مجدولة",
        "دبي والشارقة وعجمان وأم القيوين ورأس الخيمة قريبة بما يكفي لجولات يومية. وأبوظبي والعين والفجيرة ضمن جولات مجدولة",
    ),
    (
        "dessert-delivery-across-the-uae",
        "en",
        "The fee is quoted from your address at checkout, and it's free over AED 200. Pickup from Sharjah costs nothing.",
        "The fee is quoted from your address at checkout, and most areas are free above a minimum basket. The [FAQ](/faq) lists the fees by emirate. Pickup from Sharjah costs nothing.",
    ),
    (
        "dessert-delivery-across-the-uae",
        "ar",
        "تُحتسب الرسوم من عنوانك عند الدفع، وهي مجانية فوق 200 درهم. والاستلام من الشارقة بلا رسوم.",
        "تُحتسب الرسوم من عنوانك عند الدفع، والتوصيل مجاني في معظم المناطق عند بلوغ حد أدنى للطلب. تجد الرسوم حسب الإمارة في [الأسئلة الشائعة](/faq). والاستلام من الشارقة بلا رسوم.",
    ),
    (
        "dessert-delivery-across-the-uae",
        "en",
        "Order at meltingmomentscakes.com, or on WhatsApp at +971 50 368 7757.",
        "Order from the [full menu](/all-products), or [message us on WhatsApp](/contact).",
    ),
    (
        "dessert-delivery-across-the-uae",
        "ar",
        "اطلب من meltingmomentscakes.com أو على واتساب 7757 368 50 971+.",
        "اطلب من [القائمة الكاملة](/all-products)، أو [راسلنا على واتساب](/contact).",
    ),
]

#: (product, field, value today, what to write).
PRODUCTS: list[tuple[str, str, str, str]] = [
    (
        "basque-cheesecake",
        "description",
        "Silky and creamy cheesecake that melts in your mouth paired with our rich choclate sauce.",
        "Silky and creamy cheesecake that melts in your mouth paired with our rich chocolate sauce.",
    ),
    (
        "lemon-rasberry-cake-slice",
        "description",
        "Lemon sponge layers with a tangy lemon buttercream, lemon curd and a raspberry couli",
        "Lemon sponge layers with a tangy lemon buttercream, lemon curd and a raspberry coulis",
    ),
    (
        "chocolate-fudge-raspberry-cake-slice",
        "description",
        "Layers of our best selling chocolate sponge with silky ganache and layers of fresh raspberry couli",
        "Layers of our best selling chocolate sponge with silky ganache and layers of fresh raspberry coulis",
    ),
    (
        "chocolate-fudge-raspberry-cake-slice",
        "ar_description",
        "طبقات من كيكة الشوكولاتة الإسفنجية الأكثر مبيعًا لدينا مع الغاناش الحريري وطبقات من كوليسترول التوت الطازج",
        "طبقات من كيكة الشوكولاتة الإسفنجية الأكثر مبيعًا لدينا مع الغاناش الحريري وطبقات من صلصة التوت الطازج",
    ),
    (
        "vanilla-raspberry-buttercream-cake-slice",
        "ar_name",
        "شريحة كعكة زبدة التوت البري والفانيليا",
        "شريحة كعكة الفانيليا بكريمة زبدة التوت",
    ),
    (
        "eggless-fudge-brownies",
        "ar_name",
        "بدون بيض",
        "براونيز فادج بدون بيض",
    ),
    (
        "brown-butter-cookies",
        "ar_description",
        "كوكيز مطاطي مصنوع من الزبدة البنية للحصول على نكهة جوزية.",
        "كوكيز طري من الداخل مصنوع من الزبدة البنية بنكهة تشبه المكسرات.",
    ),
    (
        "mix-cookies-box-of-3",
        "description",
        "Box of 3 Mix Cookies",
        "Three cookies in one box, and you choose the flavours: brown butter, Nutella, Kinder, Lotus, red velvet and more.",
    ),
    (
        "mix-cookies-box-of-3",
        "ar_description",
        "صندوق من 3 قطع كوكيز مشكلة",
        "3 قطع كوكيز في صندوق واحد تختار نكهاتها بنفسك: الزبدة البنية ونوتيلا وكيندر ولوتس وريد فيلفيت والمزيد.",
    ),
    (
        "mix-brownies-box-of-3",
        "description",
        "Box of 3 Mix Brownies",
        "Three brownies in one box, and you choose the flavours: pistachio kunafa, tiramisu, Ferrero, Lindor, Snickers and more.",
    ),
    (
        "mix-brownies-box-of-3",
        "ar_description",
        "علبة من 3 براونيز مشكلة",
        "3 قطع براونيز في علبة واحدة تختار نكهاتها بنفسك: كنافة بالفستق وتيراميسو وفيريرو وليندور وسنيكرز والمزيد.",
    ),
    (
        "mix-brownies-and-cookies-box-of-3",
        "description",
        "Box of 3 Mix Cookies and Brownies",
        "Three brownies and cookies in one box, in any mix you like, from pistachio kunafa brownies to Nutella cookies.",
    ),
    (
        "mix-brownies-and-cookies-box-of-3",
        "ar_description",
        "صندوق من 3 أنواع من الكوكيز والبراونيز",
        "3 قطع من البراونيز والكوكيز في صندوق واحد، بأي تشكيلة تحبها، من براونيز الكنافة بالفستق إلى كوكيز نوتيلا.",
    ),
    (
        "mix-cookies-box-of-6",
        "description",
        "Box of 6 Mix Cookies",
        "Six cookies in one box, and you choose the flavours: brown butter, Nutella, Kinder, Lotus, red velvet and more.",
    ),
    (
        "mix-cookies-box-of-6",
        "ar_description",
        "صندوق من 6 قطع كوكيز مشكلة",
        "6 قطع كوكيز في صندوق واحد تختار نكهاتها بنفسك: الزبدة البنية ونوتيلا وكيندر ولوتس وريد فيلفيت والمزيد.",
    ),
    (
        "mix-brownies-box-of-6",
        "description",
        "Box of 6 Mix Brownies",
        "Six brownies in one box, and you choose the flavours: pistachio kunafa, tiramisu, Ferrero, Lindor, Snickers and more.",
    ),
    (
        "mix-brownies-box-of-6",
        "ar_description",
        "علبة من 6 قطع براونيز مشكلة",
        "6 قطع براونيز في علبة واحدة تختار نكهاتها بنفسك: كنافة بالفستق وتيراميسو وفيريرو وليندور وسنيكرز والمزيد.",
    ),
    (
        "mix-brownies-and-cookies-box-of-6",
        "description",
        "Box of 6 Mix Cookies and Brownies",
        "Six brownies and cookies in one box, in any mix you like, from pistachio kunafa brownies to Nutella cookies.",
    ),
    (
        "mix-brownies-and-cookies-box-of-6",
        "ar_description",
        "صندوق يحتوي على 6 قطع من الكوكيز والبراونيز",
        "6 قطع من البراونيز والكوكيز في صندوق واحد، بأي تشكيلة تحبها، من براونيز الكنافة بالفستق إلى كوكيز نوتيلا.",
    ),
    (
        "mix-cookies-box-of-9",
        "description",
        "Box of 9 Mix Cookies",
        "Nine cookies in one box, and you choose the flavours: brown butter, Nutella, Kinder, Lotus, red velvet and more.",
    ),
    (
        "mix-cookies-box-of-9",
        "ar_description",
        "صندوق من 9 قطع كوكيز مشكلة",
        "9 قطع كوكيز في صندوق واحد تختار نكهاتها بنفسك: الزبدة البنية ونوتيلا وكيندر ولوتس وريد فيلفيت والمزيد.",
    ),
    (
        "mix-brownies-box-of-9",
        "description",
        "Box of 9 Mix Brownies",
        "Nine brownies in one box, and you choose the flavours: pistachio kunafa, tiramisu, Ferrero, Lindor, Snickers and more.",
    ),
    (
        "mix-brownies-box-of-9",
        "ar_description",
        "علبة من 9 قطع براونيز مشكلة",
        "9 قطع براونيز في علبة واحدة تختار نكهاتها بنفسك: كنافة بالفستق وتيراميسو وفيريرو وليندور وسنيكرز والمزيد.",
    ),
    (
        "mix-brownies-and-cookies-box-of-9",
        "description",
        "Box of 9 Mix Cookies and Brownies",
        "Nine brownies and cookies in one box, in any mix you like, from pistachio kunafa brownies to Nutella cookies.",
    ),
    (
        "mix-brownies-and-cookies-box-of-9",
        "ar_description",
        "صندوق يحتوي على 9 قطع من الكوكيز والبراونيز",
        "9 قطع من البراونيز والكوكيز في صندوق واحد، بأي تشكيلة تحبها، من براونيز الكنافة بالفستق إلى كوكيز نوتيلا.",
    ),
]


#: The website's spelling of a name the marketplaces must keep matching on.
WEBSITE_NAMES: list[tuple[str, str, str]] = [
    (
        "lemon-rasberry-cake-slice",
        "Lemon Rasberry Cake Slice",
        "Lemon Raspberry Cake Slice",
    ),
]

MARKETPLACES = ("careem", "deliveroo", "keeta", "noon", "talabat")
_ALIAS_MARK = "migration 341"


def _website_names(reverse: bool) -> None:
    conn = op.get_bind()
    for slug, name, shown in WEBSITE_NAMES:
        conn.execute(
            sa.text(
                "UPDATE products SET translations = translations - 'en', updated_at = now() "
                "WHERE slug = :slug "
                "AND translations -> 'en' = jsonb_build_object('name', CAST(:shown AS text))"
                if reverse
                else "UPDATE products SET translations = translations "
                "|| jsonb_build_object('en', jsonb_build_object('name', CAST(:shown AS text))), "
                "updated_at = now() "
                "WHERE slug = :slug AND name = :name AND NOT translations ? 'en'"
            ),
            {"slug": slug, "shown": shown} | ({} if reverse else {"name": name}),
        )


def _aliases(reverse: bool) -> None:
    """The old Arabic names, approved on every marketplace. A row somebody has
    already curated for that name is left as it is."""
    conn = op.get_bind()
    if reverse:
        conn.execute(
            sa.text("DELETE FROM external_item_map WHERE approved_by = :mark"),
            {"mark": _ALIAS_MARK},
        )
        return
    for slug, field, old, _new in PRODUCTS:
        if field != "ar_name":
            continue
        for system in MARKETPLACES:
            conn.execute(
                sa.text(
                    "INSERT INTO external_item_map (id, system, external_ref, external_name, "
                    "mm_kind, product_id, approved, approved_by, match_method, created_at, updated_at) "
                    "SELECT gen_random_uuid(), :system, :ref, :old, 'product', id, true, :mark, "
                    "'manual', now(), now() FROM products WHERE slug = :slug "
                    "ON CONFLICT DO NOTHING"
                ),
                {
                    "system": system,
                    "ref": " ".join(old.lower().split()),
                    "old": old,
                    "mark": _ALIAS_MARK,
                    "slug": slug,
                },
            )


def _cms(reverse: bool) -> None:
    conn = op.get_bind()
    for slug, locale, path, old, new in CMS:
        if reverse:
            old, new = new, old
        conn.execute(
            sa.text(
                "UPDATE cms_pages SET content = jsonb_set(content, "
                "CAST(:path AS text[]), to_jsonb(CAST(:new AS text))), updated_at = now() "
                "WHERE slug = :slug AND content #>> CAST(:path AS text[]) = :old"
            ),
            {"slug": slug, "path": [locale, *path.split(",")], "old": old, "new": new},
        )


def _blog(reverse: bool) -> None:
    conn = op.get_bind()
    for slug, locale, old, new in BLOG:
        if reverse:
            old, new = new, old
        conn.execute(
            sa.text(
                "UPDATE blog_posts SET content = jsonb_set(content, CAST(:path AS text[]), "
                "to_jsonb(replace(content #>> CAST(:path AS text[]), :old, :new))), "
                "updated_at = now() "
                "WHERE slug = :slug "
                "AND position(CAST(:old AS text) IN content #>> CAST(:path AS text[])) > 0"
            ),
            {"slug": slug, "path": [locale, "body"], "old": old, "new": new},
        )


def _products(reverse: bool) -> None:
    conn = op.get_bind()
    for slug, field, old, new in PRODUCTS:
        if reverse:
            old, new = new, old
        params = {"slug": slug, "old": old, "new": new}
        if field.startswith("ar_"):
            sql = (
                "UPDATE products SET translations = jsonb_set(translations, "
                "CAST(:path AS text[]), to_jsonb(CAST(:new AS text))), updated_at = now() "
                "WHERE slug = :slug AND translations #>> CAST(:path AS text[]) = :old"
            )
            params["path"] = ["ar", field.removeprefix("ar_")]
        else:
            sql = (
                f"UPDATE products SET {field} = :new, updated_at = now() "
                f"WHERE slug = :slug AND {field} = :old"
            )
        conn.execute(sa.text(sql), params)


def upgrade() -> None:
    _cms(reverse=False)
    _blog(reverse=False)
    _products(reverse=False)
    _website_names(reverse=False)
    _aliases(reverse=False)


def downgrade() -> None:
    _aliases(reverse=True)
    _website_names(reverse=True)
    _products(reverse=True)
    _blog(reverse=True)
    _cms(reverse=True)
