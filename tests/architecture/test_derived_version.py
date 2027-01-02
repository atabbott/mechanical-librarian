"""The derived version (ADR-0108, "Ledger format and migrations").

`DERIVED_VERSION` names what preparation rebuilds: the derived DDL and seed
rows, and the evaluation constants that decide derived rows. `PINNED` names,
for each version, the digest of those and the issue whose CHANGELOG entry
declared it. A change that moves the digest fails here until it takes a new
`DERIVED_VERSION`, a new `PINNED` entry and a **Derived regeneration
required** entry, so a start of the new build asks the owner to run
`regenerate-derived`. The digest also covers the media-health kinds that a few
fixed reports state, because a start compares each stored report's kinds with
the rule's own (#1343), and the digest of every qualification record, because
an automatic decision that carries another one is no longer readable as
authority and only a regeneration replaces it (#2706). A change of meaning that moves no digest is a manual
revision: a new version whose digest is unchanged. Review catches one that
forgets it; no test can.

Plain indexes on derived tables are left out of that digest (#2149):
`regenerate-derived` updates them in place. `INDEX_PINNED` names, for each
plain-index set, its digest and the issue whose CHANGELOG entry declared it:
**Index update**, or the derived marker where the same issue took a new
`DERIVED_VERSION`. Which indexes are plain is read from SQLite's own
description of each, never from a list kept here.

Every pinned document version (tests/architecture/test_document_versions.py)
is classified exactly once: a ledger document (the ledger pin covers it), a
derived document or evaluation constant (this pin covers it), or neither (an
API response, a configuration file or a command's output). A new label must
be placed before it can land.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.domain import (
    audio_health,
    automatic_decision,
    cover_qualification_policy,
)
from mechanical_librarian.domain.audio_inspection import AudioChapter
from tests.architecture.test_document_versions import PINS
from tests.architecture.test_ledger_pin import declares, ledger_digest
from tests.support import ledger_documents
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    asserted_asin_report,
    numbered_audiobook_report,
)
from tests.support.plain_indexes import another_index_set

# {derived version: (digest, issue whose CHANGELOG entry declares it)}
PINNED: dict[int, tuple[str, int]] = {
    1: ("af3e3fc67bc6126866413fb7b31f11fd76a58ee9346d312a1deff9a8b8dcc1d9", 2040),
    2: ("8dd844723b0aaa03d8e3a42d0cfe121bb892885cceb01599d0297d9680a46992", 1880),
    3: ("bbcf85451c37eca5e577f1b63520d6d7a4eac28f184d9155d6ea27a07c4822db", 2074),
    4: ("7937db61342d8cca1f62da565e3b3e0efc9a7700e2d655b3600412edf7a243d9", 1757),
    5: ("8fc45733c87a7b54b9785a8fa7f080ffd86040705260f889b6b28f5e0296c713", 2097),
    6: ("69a95fec520b9f33962e3501e41424c3fc69f215951fa41f46e2ada9460cdde6", 2116),
    7: ("26e8f5d6794ae4b8c292c74eb832e41188a0081c4f442148c013e718791e8778", 1353),
    8: ("b1a32d0c60eb0956f9016dae7e29a9eb181ded24feab2fa544e21e83ac6ef3af", 2149),
    9: ("76a1eeb9fcd54db927e362f2315f349a9696e73a84086bce00e0afdbd864bc29", 2154),
    10: ("52ba21b9dd6ec37e877d63af101c600c66c71cb8367d1ae10a69ea7067c81868", 2155),
    11: ("efa063fb3d75cd322f86e28b5040d66ada21602a69a5d7249a72a21fe8f17edb", 2198),
    12: ("0176b569bd7315e561df4724ee7a7f7c28935b8a8fa21628146a6938306bd9dd", 2216),
    13: ("dedd79d99d1111e361daa16d2ff70369fb3484f57632aa35f8835f800c9b42a6", 2218),
    14: ("e3b98592c9086cf0d30300d5a000135d21dd3a56f430d4a79c8c0ec5a9fd03cc", 2220),
    # A manual revision: the search fold collapses whitespace runs (#2238).
    15: ("e3b98592c9086cf0d30300d5a000135d21dd3a56f430d4a79c8c0ec5a9fd03cc", 2238),
    # A manual revision: no cover is ranked or recommended without an admitted
    # recording (#2239).
    16: ("e3b98592c9086cf0d30300d5a000135d21dd3a56f430d4a79c8c0ec5a9fd03cc", 2239),
    17: ("4ecb8fa2dcfc12bd1c54a882097c6cd8e8656bcd9d54f1af13e66c0f1f0649a4", 2251),
    18: ("2f0ce63bf7c04202a002c0519dc3554f561ffafbbb44043b42890bce8e584946", 2289),
    19: ("f615cb67e6f3ce3a8e95d3103df696c0a94b64d50357fddba54c4984a8654935", 2364),
    # A manual revision: an undersized cover takes a copy of its own art before
    # other art (#2381).
    20: ("f615cb67e6f3ce3a8e95d3103df696c0a94b64d50357fddba54c4984a8654935", 2381),
    # A manual revision: a tag list with a tag that only the book linked
    # through Find this book supports is left to the owner, so an earlier
    # build's planned tag write is decided again (#2331).
    21: ("f615cb67e6f3ce3a8e95d3103df696c0a94b64d50357fddba54c4984a8654935", 2331),
    22: ("dceb9c8ea806424ecb538b02a91198e259bfb8fbc2c152cafb7ef014ea9d7c59", 2252),
    23: ("a1e82018f0e875cd455d5c9a0ecd42ea80bd9b0e970992bb124622a0356d8a3d", 2439),
    24: ("9733a4594eef173433d7a2cf17f8a610e4cf473a11b17fb272dd3b1c235a1cf9", 1522),
    25: ("947ca3839c716fa0abf94aed8779de88fd1dc19421913903170ecb7b146b95c7", 2253),
    26: ("0db0471013529006ae2cbabcd68253028c7094a37985a74f31187a0e4caeb042", 1878),
    # A manual revision: an omnibus never takes one member volume's cover
    # (#2385).
    27: ("0db0471013529006ae2cbabcd68253028c7094a37985a74f31187a0e4caeb042", 2385),
    28: ("36b9ff878b8e7238f7aa1335b0d6a8d00e47132505728268a9626f5800f074c5", 2367),
    # A manual revision: the audio reader keeps a chapter whose cut title ends
    # in a space, and reads some files and covers it refused before (#2406).
    29: ("36b9ff878b8e7238f7aa1335b0d6a8d00e47132505728268a9626f5800f074c5", 2406),
    # A manual revision: an apostrophe after a decomposed letter, and a volume
    # that names its place in a series, meet their record, so a report an
    # earlier build stored can hold another answer (#2543, #2545).
    30: ("36b9ff878b8e7238f7aa1335b0d6a8d00e47132505728268a9626f5800f074c5", 2543),
    # A manual revision: a series label or bracketed volume written in another
    # language asks or refuses, as an English one does (#2557, #2562).
    31: ("36b9ff878b8e7238f7aa1335b0d6a8d00e47132505728268a9626f5800f074c5", 2557),
    32: ("99aeaf55afcd1cb1ad31055fc99e762f90d7283ce8c7842e15028426f7e23b47", 2522),
    # A manual revision: the search fold reads a title in either Unicode form
    # and Turkish letters as a plain i (#2556), and a title's trailing ISBN is
    # set off by whitespace, never by a letter (#2667).
    33: ("99aeaf55afcd1cb1ad31055fc99e762f90d7283ce8c7842e15028426f7e23b47", 2556),
    # A manual revision: a value a source repeats with a stray space is kept
    # once, and a library title stored with separate accent characters no
    # longer stops its report, so a report an earlier build stored can hold
    # another answer (#2636).
    34: ("99aeaf55afcd1cb1ad31055fc99e762f90d7283ce8c7842e15028426f7e23b47", 2636),
    35: ("30eafbb699d5e61498e1278c07017943db32ea09f73ff61cf2504ebf7fb90fb5", 2634),
    # A manual revision: text stored with separate accents or doubled spaces is
    # compared in one form, so a stored report can hold another answer (#2670).
    # One record behind two connections no longer agrees with itself (#2697).
    36: ("30eafbb699d5e61498e1278c07017943db32ea09f73ff61cf2504ebf7fb90fb5", 2670),
    # A rights notice above an ISBN at the back of a book names no format, and
    # an ISBN-10's check character may be a lower-case x (#2525, #2452).
    37: ("0b7265e30812daa73eb8b59f8de2695fee1b39ea1c6a1bd18f344b6d21477158", 2525),
    # A manual revision: the other apostrophe (#2638), a fuller library date
    # (#2674) and a source description with line breaks (#2637) decide
    # differently over the same answers. So does a title whose article stands
    # beside a label (#2724).
    38: ("0b7265e30812daa73eb8b59f8de2695fee1b39ea1c6a1bd18f344b6d21477158", 2638),
    # An audiobook takes up to five matching iTunes listings' covers as covers
    # of one book (#2640; metadata-report-v90).
    39: ("3dc2b5cee63645ba3968bd05a9ee8fbe330d35e384cbf1889311467fb409bee1", 2640),
    # A title that loses the current title's accents or marks, or all of its
    # writing systems, is never automatic (#2555; decision policy v31).
    40: ("1cf0249516bc045d35d489607aab9fe1fba234e8b1402f69b62cc4a95bd7e446", 2555),
    # Series or Subtitle on Ignore leaves the title decided as on Ask me, and a
    # subtitle not split from the title follows its own setting (#2722, #2729).
    41: ("f4416b2059f82a7266cea6907277b34a060e0967543d6fe2a3b6a49ab6e103c5", 2722),
    # A title or author that holds an invisible spelling mark is kept as spelled
    # and compared without it (#2554, #2581; comparison policy -v7).
    42: ("3458d97062ceef9b5478f9788466c661cbd1ce0073e352f98e362600a7917dc8", 2554),
    # An ISBN-linked title that would leave a volume with only its series' name
    # is a material conflict (#2768; fixed-conservative-v57).
    43: ("47aab1f5bc10efebad70921e0aed72cd0621e26a3ae0c0b0bc71e2ced28ee42a", 2768),
    # A language's own name is read as that language, and an edition label in
    # another language refuses what the English one does (#2784;
    # fixed-conservative-v58).
    44: ("2b155779a3c16da2940e1103687243a57abc0128f43f7deae323bd5d8dda6823", 2784),
    # Activity's change numbers: triggers stamp each changed row of a table
    # that changes in place, so a refresh reads only those rows (#2756).
    45: ("c777d7da01cfeffb021bbff907f46291547e113f31573fd9c9da8ac07f08d7ef", 2756),
    # AZW3 and MOBI ebooks are read from their own header (#751;
    # metadata-report-v91).
    46: ("0537ab90278bb3063d5f3031350f5d6d5a1dbbd1b3cee559c760a93f465c8c9e", 751),
    # An audiobook in more than one file that could not be read in time has its
    # own failure reason (#2597).
    47: ("f4ce3140920d12d105148f081622fcaa527ca830e32b8a658a11fcf108260bfa", 2597),
    # A reviewer service refused for credit pauses in its own derived table,
    # reviewer_service_holds (#2279).
    48: ("6aef1564e4f88bc99474edbe8320b0480cc341b71c7660abb0ec1dce75570a65", 2279),
    # A title or author spelled another way in the same script is matched, and
    # the library's spelling stands (#2790; metadata-report-v92,
    # fixed-conservative-v59). A title is never moved behind its article
    # automatically (#2796; decision policy v32).
    49: ("f75f881b190a21e370da3f54d91106aa064c64d5549f79c7ba527aef3e18572f", 2790),
    # A manual revision: the stored search and sort keys fold accents (#2794),
    # and the volume rule also reads a spelling mark as a space (#2768).
    50: ("f75f881b190a21e370da3f54d91106aa064c64d5549f79c7ba527aef3e18572f", 2794),
    # A title labelled abridged or unabridged refuses an Audible listing of the
    # other cut (#2797; metadata-report-v93, fixed-conservative-v60).
    51: ("30f96f1efd1687b7bec886fc36485317e9122a171b82b05749d57f23a037c96b", 2797),
    # A name list refused for its marks still counts against one that leaves a
    # person out (#2820; deterministic-shadow-decision-policy-v33).
    52: ("d17d08bef7c772dd96a9b5bb2e48abe37c1a03a708783e442497d6cb900fde72", 2820),
    # A failed cover answer names the reviewer attempt it came from, so a copy
    # is paced from that attempt (#2292; cover-consideration-v12).
    53: ("3c911235fc842e2a97cc2d207ab7c2833669df7e905c305c01eef365a49a446a", 2292),
    # Thirteen digits are an ISBN only under 978 or 979, and a current ISBN or
    # ASIN that is not valid is offered a valid one with Automatic held
    # (#2429, #2452; metadata-report-v94, fixed-conservative-v61).
    54: ("846b004c0454e997694a53502837ea14f1232ea300af5bb514644c476e858346", 2429),
    # A name in full-width letters is not written over the ordinary one, nor
    # does its width hide a dropped mark (#2823; shadow decision policy v34).
    55: ("46cc8d5252b69502dc2222d1ec0f30dd14ca1653c75c30747a13b66abdf60e12", 2823),
    # An edition label, statement or performance tag that holds an invisible mark
    # is read as the same words without it (#2819; fixed-conservative-v62).
    56: ("2714a5cac47bc1f7516ee877a079fd5381d0700ca772bddf600e9549cbb8d0e4", 2819),
    # A manual revision: Automatic's description needs Description set to
    # Automatic, so one admitted under Ask me before the upgrade is retired
    # (#2354).
    57: ("2714a5cac47bc1f7516ee877a079fd5381d0700ca772bddf600e9549cbb8d0e4", 2354),
    # An accent on a one-letter word is not dropped where the source adds words
    # around it, and a title is decided alone when its subtitle has nothing to
    # split (#2809, #2810; shadow decision policy v35).
    58: ("b651605c3d53fc4ec95463786bd58c44c0e4dced7bee27037e0b008e3ea6c951", 2809),
    # A description waiting to be asked again says whether the product or the
    # owner asked, so only the owner's is left out of the upgrade notice's
    # count (#2833).
    59: ("efc931a6c46dc54b3e5b3fee8cccb058d4b84ec6c0bd7b877b138aafd80e9399", 2833),
    # Each manifest track states its declared disc, and its sequence is the
    # declared track number, not the play position (#1343; metadata-report-v95).
    60: ("1249b24ff67559e135dc2803066c60259d9d7f46e1d1dee3beecae02ad9f1407", 1343),
    # A source that names every current person counts against a list that leaves
    # one out (#2824; shadow decision policy v36).
    61: ("22f592817bc9ed410069d1d22e6c668cb646cf355918dd0a2c131ef78be70d11", 2824),
    # Each audiobook report states the kinds of file problem it supports, and a
    # failed preparation names an audiobook of too many files or an EPUB under
    # DRM (#1343).
    62: ("ad765b1198fe0d542ff462a7e38bbe487139e7f78cd98e641fcf82eb12edc025", 1343),
    # The title half of a split is held beside a stored subtitle that says
    # something else (#2838; shadow decision policy v37).
    63: ("2bbdeb4d70fee6df3f34db01d5a74ad0c5990415e66a207732f635b19d724d5b", 2838),
    # Media health compares a recording with every edition (#1343).
    64: ("695297fa8ef13938a1ab136454b9cf5b57482591287a8dde01fb8c8f79d52825", 1343),
    # A manual revision: Automatic never writes an adviser's rewrite holding
    # a link, an address or an invisible character no source holds, so one
    # admitted before the upgrade is retired (#2771). Pinned again when the
    # digest began to cover the qualification records (#2706), which had not
    # changed since before version 1.
    65: ("99dd5205c1b564f2e586ce7a12d79f58823edfd46f0ab1deb2e4c8da1e41803e", 2771),
    # A dramatised audiobook matches a listing that says it is a dramatisation
    # (#2787), and a title is offered in the capitals most sources give it
    # (#2728; fixed-conservative-v63).
    66: ("ab22b16c29a05881e34aa10b3de75474ffd5771d1543c02fdf27793e032c65be", 2787),
    # An empty subtitle one source offers no longer asks unless it comes from
    # splitting the title (#2766), and each AZW3 or MOBI whose header declares
    # encryption is a kind of file problem (#2845). A description refused at
    # its daily limit says so (#2798).
    67: ("64ff7c8b7233e8768c1e55900cce7e0666edb683d10ad79aa1903ee73919d45a", 2766),
    # An owner's chosen description not yet written is checked on its own
    # case, and is asked again once it can no longer write (#2175). An empty
    # or undetermined language is filled on two independent sources with no
    # local evidence (#2251; shadow decision policy v38).
    68: ("190e433a76454f6effa3654e337ee5492d9515043e6bf354afbfa713af206372", 2175),
    # Media health states a long recording without chapters, and chapters
    # titled only by their position (#1521).
    69: ("39664172d63e64be501e396c0cf222acf95651d0b49d419699afe39873f16623", 1521),
    # Titles, authors and covers that differ only in how they are written are
    # decided as the same value (#2250; fixed-conservative-v64 and shadow
    # decision policy v39).
    70: ("378607e27f38334f16a9dcce9cb89d8cb3967ea9b7676be824538272cba9c21b", 2250),
    # A preparation run can record that a save added a metadata source to a
    # library as its cause (#1495).
    71: ("924ad727ec6d410f3a4909de8cd11ad06c3858c9989331d205f8da767229e0e0", 1495),
    # A source listing one book twice is not a second work; authors are
    # compared person by person; the book's own longer title and a narrator
    # tag joining the names no longer ask (#2901; fixed-conservative-v65).
    72: ("a33832b34ce9cc97caeea919ca5d07e79e17d9d9dc59bc3135ead0d820966b45", 2901),
    # An ebook's language no source names is replaced by the one they all name
    # (#2256; fixed-conservative-v66, shadow decision policy v40). An empty
    # ebook ISBN the file states is written without its own record, and an
    # unaccepted recording's format-only genres take the one offered list
    # (#2898). An ebook offered several series is left to the owner (#2932).
    73: ("4f5ea74561ee63c4e462e15df7cbc58d2be54989a1da8b50e39b9761a0de6a99", 2256),
    # An empty description or genre list the Book matching level fills is decided
    # by the live set, and a short catalogue note is never the description chosen
    # (#2899; shadow decision policy v41). Authors are offered in the order and
    # capitals Audiobookshelf keeps: the names a book has stay as they are and
    # new names follow (#2880, #2884; fixed-conservative-v67).
    74: ("2feea6669d26188bce20277614a0fc43e21ace43d16f1c032f6a4f3e988e1191", 2899),
    # The genres offered to the owner are read through the shipped starter
    # list, whose version joins the digest (#1347; fixed-conservative-v68). One
    # proven record fills an empty series, description or genres field, and the
    # refusals it adds decide those fields again (#1311). An empty series takes
    # the one the evidence agrees on (#1746, #1748).
    75: ("803ffd1a3b5313ce555bb260fc79d66ba8a8f1ba3f9a14b8aab823f7d606504a", 1347),
    # A record an owner's link keeps decides like any other match, so the
    # link's own outcomes, reason and note are gone (#2893).
    76: ("aa0b578162776b3d5d91ea89701169435f5010a48fce44ee66acd0c9e758bee0", 2893),
    # The genre names each report holds or is sent, and the list revision a
    # set read under an owner's changes was read under (#1347).
    77: ("2b7389b5dfcc62b79a0c8312902d180e532de909d27b272fad27fad4aa276a7a", 1347),
    # Where the monthly limit stands, each question's largest worst case, the
    # unconfirmed run that pauses a service, and the codes of a question left
    # out at the limit (#2278).
    78: ("5fcdf614079898762387826c1043bec90ff49d51046336c046e7e559c5c04fa3", 2278),
    # Automatic reads genres through the genre list, and the F46 record names
    # Tidy and add's audiobook renames (#1347).
    79: ("08db7d14ff32d42624ddd00fc3a8138eebf9ae79f04285cbdba0f8264f5e6821", 1347),
    # A Hardcover genre is read from its readers' votes, which the report keeps
    # (#1347; metadata-report-v96, fixed-conservative-v70).
    80: ("4c4ffbef313dd20fe98a8594691a8ca6848c9035895e12c74cea18e45e9bc56a", 1347),
    # Tidy and add also acts where no source offers the book a genre (#1347).
    81: ("c8c2d88ec11684f999559b0249677b58c13336b7fef8af83b998d20790338fee", 1347),
    # That tidy no longer waits for a candidate limit (#2983).
    82: ("2f2c8eed9e73af1c31a9c2d335a19724887b92cb4b163ee82dc8e634dc8a8530", 2983),
    # Automatic makes the cover replacements the replay checked (#1418).
    83: ("15f4fcba4e77ec1b81a9b8d78c86078032bae789e2daf4262b5debfc07513ad9", 1418),
    # The taste profile switches covers once its owner turns it on (#1418).
    84: ("8341ed205b554df4b973b84ee4ddd7ebf0a181d727aa58ebce5671e02fabebf9", 1418),
    # Ebooks and audiobooks share ten automatic rules (#2992;
    # fixed-conservative-v71, deterministic-shadow-decision-policy-v46). An
    # ebook title is kept when one source disagrees or nothing else is offered
    # (#2999), and a series the book's own title names fills an empty field
    # (#3000).
    85: ("e24230d81844f4e80ff16dfaae662db3b85e9cecbdf7b2e18943f867391edc10", 2992),
    # A source's own placeholder is never an ebook's description (#3015;
    # deterministic-shadow-decision-policy-v47).
    86: ("c84a16a3b9e440eff7d744032e028a7e67b5a230099f60f1b4fe75b6cb1765e4", 3015),
    # An owner's answer still to be written is carried to a review that offers
    # no choice, and its field asks again where it cannot be (#3013).
    87: ("5eaa30264efc04a2532e988f82560601f9c0fa55e25067a69c4e04c8348e974c", 3013),
    # A manual revision: an ebook's own ISBN record proves it when only the
    # writing of its title or authors differs (#2998).
    88: ("5eaa30264efc04a2532e988f82560601f9c0fa55e25067a69c4e04c8348e974c", 2998),
    # A manual revision: a title marked as an extract or a teaser is not proven
    # by the whole book's record (#2998).
    89: ("5eaa30264efc04a2532e988f82560601f9c0fa55e25067a69c4e04c8348e974c", 2998),
    # A record of another book than the linked one decides nothing (#2936), a
    # variant word counts only as an edition label (#3004), two proven series
    # that differ ask (#3014), an unusable source name is left out (#2948), and
    # a finished work holds the Book matching level it ended under (#2927;
    # fixed-conservative-v72, deterministic-shadow-decision-policy-v48). A
    # title, subtitle or series only the wider Book matching offers asks in
    # Attention and Library as on its page (#3050).
    90: ("b353034bb56457a16adbe5760149df06e4ecafb4116197c3ab54691e49ced1f7", 3014),
    # Automatic leaves an audiobook's ASIN to the owner when the record is of
    # another version of the recording (#3059;
    # deterministic-shadow-decision-policy-v49).
    91: ("1abfe0ace9e12a14fbbea06055ed4ef1f8c115879d3afa46f409374712df5be3", 3059),
    # An ebook's own ISBN record proves it by its main title and authors,
    # whatever text stands around the title (#3075), and any title that names
    # Booktrack leaves the ASIN to the owner, not only "Booktrack Edition"
    # (#3079; deterministic-shadow-decision-policy-v50).
    92: ("31aad24975249bd1b527c365180fd09b85143dacf24d265602b610b73b22f175", 3075),
    # Titles that differ only in added text are settled (#3076;
    # fixed-conservative-v73), and an ebook with no series gets every series of
    # the one list, while a series one source names after an author's universe
    # asks (#3074; both deterministic-shadow-decision-policy-v51).
    93: ("f92d1de2513efe2986b82c35c730e693b064f35a48f01ddb44718bdeb4aebb3c", 3076),
    # A manual revision: a source's description with a line break and a character
    # outside ASCII is read instead of refused, so the same answers decide
    # differently (#3091).
    94: ("f92d1de2513efe2986b82c35c730e693b064f35a48f01ddb44718bdeb4aebb3c", 3091),
    # A title gives up a series only once the library holds it, and a title
    # Automatic wrote no longer asks again (#3087, #3099;
    # fixed-conservative-v74, deterministic-shadow-decision-policy-v52).
    95: ("62fbf0788f2a8568674524cceb8aa9f14c911bef874b153f3289303792b8f3aa", 3087),
}
# {plain-index set: (digest, issue whose CHANGELOG entry declares it)}
INDEX_PINNED: dict[int, tuple[str, int]] = {
    1: ("7954960ed0b45756d7745c3c92ec2637b34f279e8790836c9e1d8666a0010421", 2149),
    # The genre names' token index (#1347).
    2: ("d4c844ec640244dc7a1c17863001f0d09ec7356c35384312c5eb6bceaa8344a1", 1347),
}

_DOMAIN = "mechanical_librarian.domain."
_APPLICATION = "mechanical_librarian.application."

# Each module that holds the digest of a qualification record (ADR-0087).
_QUALIFICATION_MODULES = (
    "audiobook_decision_qualification",
    "automatic_decision",
    "contributor_display_qualification",
    "cover_qualification_policy",
    "rich_metadata_qualification",
)
# What decides a derived row: derived documents and evaluation constants.
DERIVED: frozenset[tuple[str, str]] = frozenset(
    {
        (_DOMAIN + "proposal_set", "PROPOSAL_SCHEMA"),
        (_DOMAIN + "proposal_set", "POLICY_VERSION"),
        (_DOMAIN + "starter_genres", "STARTER_GENRE_LIST_VERSION"),
        (_DOMAIN + "review_case", "REVIEW_CASE_SCHEMA"),
        (_DOMAIN + "review_case", "LEVEL_OFFER_SCHEMA"),
        (_DOMAIN + "level_proposal_set", "LEVEL_PROPOSAL_SET_SCHEMA"),
        (_APPLICATION + "cover_consideration", "SCHEMA_VERSION"),
        (_DOMAIN + "shadow_review_actions", "ACTION_POLICY_VERSION"),
        (_DOMAIN + "cover_automatic_decision", "SCHEMA_VERSION"),
        (_APPLICATION + "cover_packet_semantics", "COVER_REVIEW_PACKET_SCHEMA"),
        (_APPLICATION + "cover_policy", "POLICY_SCHEMA_VERSION"),
        (_APPLICATION + "cover_policy", "SCHEMA_VERSION"),
        (_DOMAIN + "shadow_outcome", "SHADOW_OUTCOME_SCHEMA"),
        (_APPLICATION + "cover_identity", "SCHEMA_VERSION"),
        (_DOMAIN + "audio_inspection", "AUDIO_INSPECTION_SCHEMA"),
        (_DOMAIN + "metadata_report", "REPORT_SCHEMA"),
        (_DOMAIN + "metadata_report", "COMPARISON_VERSION"),
        (_DOMAIN + "epub_opening", "EPUB_OPENING_EXTRACTOR_VERSION"),
        (_DOMAIN + "epub_opening", "EPUB_OPENING_REPORT_SCHEMA"),
        (_DOMAIN + "shadow_decision", "DECISION_POLICY_VERSION"),
        (_APPLICATION + "cover_observation", "SCHEMA_VERSION"),
        (_APPLICATION + "cover_observation", "OUTPUT_SCHEMA_VERSION"),
        (_DOMAIN + "shadow_review", "PACKET_SCHEMA"),
        (_DOMAIN + "epub_inspection", "EPUB_INSPECTION_SCHEMA"),
        (_DOMAIN + "kindle_inspection", "KINDLE_INSPECTION_SCHEMA"),
        (_DOMAIN + "cover_qualification", "COVER_ELECTION_QUALIFICATION_SCHEMA"),
    }
)
# Neither partition holds these: API responses, configuration and packaged
# files, documents sent to a reviewer, the batch catalogue's own file, and
# commands' outputs.
NEITHER: frozenset[tuple[str, str]] = frozenset(
    {
        (_APPLICATION + "configuration", "CONFIG_SCHEMA"),
        (_DOMAIN + "reviewer_cost", "REVIEWER_COST_EVIDENCE_SCHEMA"),
        (_APPLICATION + "cover_taste_contract", "COVER_TASTE_BUILD_PACKET_SCHEMA"),
        ("mechanical_librarian.interfaces.web.app", "REVIEW_TASTE_PROFILE_SCHEMA"),
        (_APPLICATION + "review_covers", "REVIEW_COVERS_SCHEMA"),
        (_APPLICATION + "review_covers", "REVIEW_COVER_CALIBRATION_SCHEMA"),
        (_APPLICATION + "review_application", "REVIEW_PREPARATION_SCHEMA"),
        (
            "mechanical_librarian.infrastructure.settings_authority",
            "REVIEW_BOOTSTRAP_SCHEMA",
        ),
        (_APPLICATION + "reviewer_access", "REVIEWER_ACCESS_VIEW_SCHEMA"),
        (_APPLICATION + "reviewer_access", "REVIEWER_LAB_ACCESS_VIEW_SCHEMA"),
        (
            _APPLICATION + "reviewer_model_families",
            "REVIEWER_MODEL_FAMILIES_SCHEMA",
        ),
        (_APPLICATION + "review_web", "REVIEW_CASE_DETAIL_SCHEMA"),
        (_APPLICATION + "review_web", "HUMAN_DECISION_ACK_SCHEMA"),
        (_APPLICATION + "review_web", "REVIEW_CASE_EVIDENCE_SCHEMA"),
        (_APPLICATION + "review_web", "REVIEW_CASE_HISTORY_SCHEMA"),
        (_APPLICATION + "review_web", "OWNER_LINK_HISTORY_EVENT_SCHEMA"),
        (_APPLICATION + "review_web", "OWNER_LINK_VIEW_SCHEMA"),
        (_APPLICATION + "metadata_policy", "PREVIEW_OUTCOME_SAMPLE_SCHEMA"),
        ("mechanical_librarian.interfaces.web.app", "METADATA_POLICY_NOTEBOOK_SCHEMA"),
        (
            "mechanical_librarian.interfaces.web.app",
            "METADATA_POLICY_TRANSITION_SCHEMA",
        ),
        (
            "mechanical_librarian.interfaces.web.app",
            "METADATA_POLICY_ACTIVATION_SCHEMA",
        ),
        (_APPLICATION + "review_web", "REVIEW_ATTENTION_SCHEMA"),
        (_APPLICATION + "review_web", "REVIEW_LIBRARY_SCHEMA"),
        (_APPLICATION + "genre_lists", "REVIEW_GENRE_LIST_SCHEMA"),
        (_APPLICATION + "genre_lists", "REVIEW_GENRE_UNKNOWN_SCHEMA"),
        (_APPLICATION + "genre_lists", "REVIEW_GENRE_SEARCH_SCHEMA"),
        (_APPLICATION + "genre_lists", "REVIEW_GENRE_WORKS_SCHEMA"),
        (_APPLICATION + "genre_lists", "GENRE_LIST_CHANGE_SCHEMA"),
        (_APPLICATION + "genre_answers", "GENRE_ANSWER_APPLICATION_SCHEMA"),
        (_APPLICATION + "review_web", "REVIEW_REPORT_DETAIL_SCHEMA"),
        (
            _APPLICATION + "continuous_field_effects",
            "CONTINUOUS_FIELD_ACTIVITY_SCHEMA",
        ),
        (_DOMAIN + "upgrade_notice", "UPGRADE_NOTICE_SCHEMA"),
        (_APPLICATION + "batch", "BATCH_MANIFEST_SCHEMA"),
        ("mechanical_librarian.adapters.persistence.catalogue", "CATALOGUE_SCHEMA"),
        (_APPLICATION + "operations", "OPERATIONAL_STATUS_SCHEMA"),
        ("scripts.cold_start_report", "COLD_START_REPORT_SCHEMA"),
        ("scripts.owner_latency_probe", "OWNER_LATENCY_REPORT_SCHEMA"),
        ("scripts.settled_library_report", "SETTLED_LIBRARY_REPORT_SCHEMA"),
        ("scripts.qualify_exact_artifact", "EXACT_ARTIFACT_EVIDENCE_SCHEMA"),
        ("scripts.recoverability_evaluator", "INPUT_SCHEMA"),
        ("scripts.recoverability_evaluator", "OUTPUT_SCHEMA"),
        ("scripts.verify_qualification_records", "QUALIFICATION_CURRENT_SCHEMA"),
        ("scripts.admission_rule_ledger", "LEDGER_SCHEMA"),
        (
            "scripts.qualify_audiobookshelf_field_effect",
            "AUDIOBOOKSHELF_FIELD_EFFECT_SCHEMA",
        ),
        (
            "scripts.qualify_container_lifecycle",
            "CONTAINER_LIFECYCLE_EVIDENCE_SCHEMA",
        ),
        # A wire document read from ledger rows; nothing stores it (#2155).
        ("mechanical_librarian.domain.upgrade_notice", "UPGRADE_NOTICE_SCHEMA"),
    }
)


def _value(module: str, constant: str) -> str:
    current = getattr(importlib.import_module(module), constant)
    return str(getattr(current, "value", current))


def _qualification_records() -> list[list[str]]:
    """Every record digest a stored automatic decision is checked against, by
    name: a new record in one of these modules is covered without being listed
    here. One that does not exist yet is `None`, and joins when it is made."""
    records: dict[str, str] = {}
    for module in _QUALIFICATION_MODULES:
        names = vars(importlib.import_module(_DOMAIN + module))
        records.update(
            (name, str(value))
            for name, value in names.items()
            if name.endswith("_SHA256")
        )
    return sorted([name, value] for name, value in records.items())


def _media_health() -> list[list[str]]:
    """The kinds each fixed report states, at both sides of each rule's bound.

    The recording runs 58,244.201 s. Its edition's two chapters run 29,100 s
    each. A recording of 3,601 s stands beside the last four editions, at ten
    minutes; the long one stands at a tenth of an edition's running time. The
    last reports hold no chapters at an hour and just under it, then chapter
    lists whose titles do and do not say more than their position.
    """
    chapters = (
        tuple(
            AudioChapter(ordinal, start * 1000, end * 1000)
            for ordinal, start, end in ((1, 0, first), (2, first, 2 * first))
        )
        for first in (29_102, 29_103)
    )
    return [
        [value.kind.value for value in audio_health.derive_audio_health(report)]
        for report in (
            *(
                asserted_asin_report(
                    provider_duration=duration, local_asin="B0SYNE7P1K"
                )
                for duration in ("58334.000", "58335.000")
            ),
            *(admitted_audiobook_report(chapters=value) for value in chapters),
            numbered_audiobook_report(library="audio", item="item-1"),
            *(
                asserted_asin_report(
                    provider_duration=stated,
                    local_duration=local,
                    local_asin="B0SYNE7P1K",
                )
                for local, stated in (
                    ("58244.201", "64715.000"),
                    ("58244.201", "64716.000"),
                    ("58244.201", "52950.000"),
                    ("58244.201", "52949.000"),
                    ("3601.000", "4200.000"),
                    ("3601.000", "4201.000"),
                    ("3601.000", "3002.000"),
                    ("3601.000", "3001.000"),
                    ("3600.000", "3600.000"),
                    ("3599.000", "3599.000"),
                )
            ),
            *(
                admitted_audiobook_report(
                    chapters=tuple(
                        AudioChapter(ordinal, start, start + 29_100_000, title)
                        for ordinal, start, title in (
                            (1, 0, first),
                            (2, 29_100_000, "Part II"),
                        )
                    )
                )
                for first in ("Chapter 1", "Ember Tide Protocol 1", "Prologue")
            ),
        )
    ]


def derived_digest() -> str:
    """The digest of what this build's preparation rebuilds."""
    build = schema.build_partition()
    # The browse-fact seed names the Unicode version of the Python running
    # the build, not code: a store folded under another is regenerated at
    # startup (`browse_fact_identity_is_current`), so the pin leaves it out
    # and holds under every Python the build runs on.
    seeds = tuple(
        (
            table,
            tuple(
                (row[0], "<runtime Unicode version>", *row[2:])
                if table == "browse_fact_identity"
                else row
                for row in rows
            ),
        )
        for table, rows in build.derived_seed_rows
    )
    payload = {
        "ddl": build.derived_schema_digest,
        "seeds": repr(seeds),
        "evaluation": sorted(
            [module, constant, _value(module, constant)] for module, constant in DERIVED
        ),
        "media_health": _media_health(),
        "position_words": sorted(
            audio_health._POSITION_WORDS
            | audio_health._NUMBER_WORDS
            | audio_health._JOINING_WORDS
        ),
        "qualification": _qualification_records(),
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def test_the_derived_version_is_the_latest_pin() -> None:
    assert schema.DERIVED_VERSION == max(PINNED)


def test_the_pin_names_this_builds_derived_partition() -> None:
    assert PINNED[schema.DERIVED_VERSION][0] == derived_digest(), (
        "what preparation rebuilds changed: give it a new DERIVED_VERSION, pin "
        "it here and declare **Derived regeneration required** (ADR-0108)"
    )


def test_every_pinned_document_version_is_classified_once() -> None:
    ledger = ledger_documents.labels()
    pinned = {(module, constant): literal for module, constant, literal in PINS}
    classes = {
        key: [
            name
            for name, member in (
                ("ledger", literal in ledger),
                ("derived", key in DERIVED),
                ("neither", key in NEITHER),
            )
            if member
        ]
        for key, literal in pinned.items()
    }
    assert {key: found for key, found in classes.items() if len(found) != 1} == {}
    assert (DERIVED | NEITHER) <= pinned.keys()


def test_the_pin_moves_with_an_evaluation_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative control: a policy version bump moves the derived digest."""
    before = derived_digest()
    module = importlib.import_module(_DOMAIN + "proposal_set")
    monkeypatch.setattr(module, "POLICY_VERSION", "fixed-conservative-v0")
    assert derived_digest() != before


def test_the_fixed_reports_stand_at_the_media_health_bounds() -> None:
    absent, positional = "chapters_absent", "chapter_titles_positional"
    assert _media_health() == [
        [absent],
        ["runtime_short_of_provider"],
        [positional],
        ["chapter_structure_mismatch", positional],
        ["container_unexpected", "track_sequence_disorder", "track_sequence_gap"],
        ["runtime_short_of_provider"],
        ["runtime_short_of_every_edition", "runtime_short_of_provider"],
        [],
        ["runtime_longer_than_every_edition"],
        ["runtime_short_of_provider"],
        ["runtime_short_of_every_edition", "runtime_short_of_provider"],
        [],
        ["runtime_longer_than_every_edition"],
        [absent],
        [],
        [positional],
        [positional],
        [],
    ]


@pytest.mark.parametrize(
    ("module", "constant", "changed"),
    (
        ("audio_health", "derive_audio_health", lambda _report: ()),
        ("audio_health", "RUNTIME_BAND_TIGHT_SECONDS", 91),
        ("audio_health", "RUNTIME_FAR_SECONDS", 601),
        ("audio_health", "RUNTIME_FAR_DIVISOR", 9),
        ("audio_health", "CHAPTERS_EXPECTED_SECONDS", 3601),
        ("audio_health", "_POSITION_WORDS", frozenset({"chapter"})),
        ("audiobook_corroboration", "CHAPTER_DURATION_TOLERANCE_SECONDS", 3),
    ),
)
def test_the_pin_moves_with_a_media_health_rule(
    monkeypatch: pytest.MonkeyPatch, module: str, constant: str, changed: object
) -> None:
    before = derived_digest()
    monkeypatch.setattr(importlib.import_module(_DOMAIN + module), constant, changed)
    assert derived_digest() != before


def test_every_digest_an_automatic_decision_carries_is_a_covered_record() -> None:
    covered = {digest for _, digest in _qualification_records()}
    assert {
        automatic_decision.qualification_manifest_sha256(*identity.split(":", 1))
        for identity in automatic_decision.QUALIFIED_POLICY_OPTIONS
    } <= covered
    # The one cover record; an audiobook cover carries the audiobook record.
    assert (
        cover_qualification_policy.COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256
        in covered
    )


@pytest.mark.parametrize(
    ("module", "constant"),
    (
        ("automatic_decision", "F19A_QUALIFICATION_MANIFEST_SHA256"),
        ("rich_metadata_qualification", "F20_QUALIFICATION_CANDIDATE_SHA256"),
        ("contributor_display_qualification", "F38_QUALIFICATION_MANIFEST_SHA256"),
        ("audiobook_decision_qualification", "F46_QUALIFICATION_MANIFEST_SHA256"),
        (
            "cover_qualification_policy",
            "COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256",
        ),
        ("cover_qualification_policy", "TASTE_REPLACEMENT_QUALIFICATION_SHA256"),
    ),
)
def test_the_pin_moves_with_a_qualification_record(
    monkeypatch: pytest.MonkeyPatch, module: str, constant: str
) -> None:
    """A changed record leaves stored decisions no page can read, so the
    release that changes it regenerates them (#2706)."""
    before = derived_digest()
    # A module that imports the constant holds its own copy of it.
    for holder in _QUALIFICATION_MODULES:
        loaded = importlib.import_module(_DOMAIN + holder)
        if constant in vars(loaded):
            monkeypatch.setattr(loaded, constant, "f" * 64)
    assert derived_digest() != before


def test_each_pinned_derived_version_is_declared_in_the_changelog() -> None:
    """The cutover's version came with **Clean rebuild required**; every later
    one declares **Derived regeneration required**."""
    for version, (_, issue) in PINNED.items():
        marker = (
            "Clean rebuild required"
            if version == 1
            else "Derived regeneration required"
        )
        assert declares(marker, issue), (version, issue)


# --- Plain indexes (#2149) ----------------------------------------------------


def plain_index_digest() -> str:
    """The digest of this build's plain indexes on derived tables."""
    build = schema.build_partition()
    encoded = json.dumps(
        sorted(
            [name, table, sql]
            for kind, name, table, sql in build.derived_objects
            if name in build.plain_indexes
        ),
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def test_the_index_pin_names_this_builds_plain_indexes() -> None:
    assert INDEX_PINNED[max(INDEX_PINNED)][0] == plain_index_digest(), (
        "the plain indexes on derived tables changed: pin the new set here and "
        "declare **Index update** (ADR-0108)"
    )


def test_every_index_of_the_build_is_classified_from_sqlite() -> None:
    """Each derived index is plain or not by SQLite's description of it in a
    fresh schema; no ledger index is ever plain."""
    build = schema.build_partition()
    connection = sqlite3.connect(":memory:")
    try:
        schema._create_schema(connection)
        derived = {
            name for kind, name, _, _ in build.derived_objects if kind == "index"
        }
        plain = {name for name in derived if schema._plain_index(connection, name)}
    finally:
        connection.close()
    assert plain == build.plain_indexes
    assert len(plain) == 28
    assert derived - plain == {
        "cover_taste_judgements_pair",
        "review_preparation_presentation_recent",
    }
    ledger = {name for kind, name, _, _ in build.ledger_objects if kind == "index"}
    assert ledger and not ledger & build.plain_indexes


_PLAIN_CASES = {
    "plain_key": "CREATE INDEX i ON t(a)",
    "descending_key": "CREATE INDEX i ON t(a DESC,b)",
    "is_not_null": "CREATE INDEX i ON t(a) WHERE b IS NOT NULL",
    "equals": "CREATE INDEX i ON t(a) WHERE b='a'",
    "in": "CREATE INDEX i ON t(a) WHERE b IN ('a','b')",
    "and": "CREATE INDEX i ON t(a) WHERE b='a' AND c IS NULL",
}
_NOT_PLAIN_CASES = {
    "unique": "CREATE UNIQUE INDEX i ON t(a)",
    "expression": "CREATE INDEX i ON t(a+0)",
    "function": "CREATE INDEX i ON t(lower(a))",
    "casefold": "CREATE INDEX i ON t(ml_casefold(a))",
    "collate": "CREATE INDEX i ON t(a COLLATE NOCASE)",
    "generated_column": "CREATE INDEX i ON t(g)",
    "function_where": "CREATE INDEX i ON t(a) WHERE lower(a)='x'",
    "column_where": "CREATE INDEX i ON t(a) WHERE a=b",
    "or_where": "CREATE INDEX i ON t(a) WHERE a='x' OR b='y'",
    "parenthesised_where": "CREATE INDEX i ON t(a) WHERE (b='x')",
    "collate_where": "CREATE INDEX i ON t(a) WHERE b='x' COLLATE NOCASE",
    "quoted_identifier": 'CREATE INDEX i ON t("a")',
    "bracket_identifier": "CREATE INDEX i ON t([a])",
    "rowid": "CREATE INDEX i ON t(rowid)",
}


@pytest.mark.parametrize(
    ("sql", "plain"),
    [
        *((sql, True) for sql in _PLAIN_CASES.values()),
        *((sql, False) for sql in _NOT_PLAIN_CASES.values()),
    ],
    ids=[*_PLAIN_CASES, *_NOT_PLAIN_CASES],
)
def test_the_classifier_reads_sqlites_description(sql: str, plain: bool) -> None:
    connection = sqlite3.connect(":memory:")
    try:
        schema._register_casefold(connection)
        connection.execute(
            "CREATE TABLE t(a TEXT, b TEXT, c TEXT, "
            "g TEXT GENERATED ALWAYS AS (a) VIRTUAL, UNIQUE(a,b), PRIMARY KEY(c))"
        )
        try:
            connection.execute(sql)
        except sqlite3.OperationalError:
            # SQLite itself refuses an index on the rowid.
            assert not plain
            return
        assert schema._plain_index(connection, "i") is plain
        # The constraints' own indexes are SQLite's, never plain.
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'sqlite_autoindex_*'"
        ).fetchall():
            assert not schema._plain_index(connection, name)
    finally:
        connection.close()


def test_each_derived_tables_other_indexes_precede_its_plain_ones() -> None:
    """An index update recreates only a table's plain indexes, after the rest,
    so a fresh build must create them last for its index order to match."""
    build = schema.build_partition()
    seen: dict[str, bool] = {}
    for kind, name, table, _ in build.derived_objects:
        if kind != "index":
            continue
        plain = name in build.plain_indexes
        assert plain or not seen.get(table), (table, name)
        seen[table] = seen.get(table, False) or plain


def _pins() -> tuple[str, str, str]:
    return derived_digest(), plain_index_digest(), ledger_digest()


def test_a_plain_index_moves_only_the_index_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    derived, plain, ledger = _pins()
    another_index_set(
        monkeypatch,
        add=("CREATE INDEX planted ON review_cases(report_id,review_case_id)",),
    )
    assert "planted" in schema.build_partition().plain_indexes
    moved = _pins()
    assert (moved[0], moved[2]) == (derived, ledger)
    assert moved[1] != plain


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE UNIQUE INDEX planted ON review_cases(report_id,review_case_id)",
        "CREATE INDEX planted ON review_cases(report_id||'')",
        "CREATE INDEX planted ON review_cases(report_id COLLATE NOCASE)",
        "CREATE INDEX planted ON review_cases(ml_casefold(report_id))",
        "CREATE INDEX planted ON review_cases(report_id) WHERE lower(report_id)='x'",
    ],
    ids=["unique", "expression", "collate", "casefold", "function_where"],
)
def test_a_non_plain_derived_index_moves_the_derived_pin(
    monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    derived, plain, ledger = _pins()
    another_index_set(monkeypatch, add=(sql,))
    assert "planted" not in schema.build_partition().plain_indexes
    moved = _pins()
    assert (moved[1], moved[2]) == (plain, ledger)
    assert moved[0] != derived


def test_an_index_on_a_ledger_table_moves_the_ledger_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    derived, plain, ledger = _pins()
    another_index_set(
        monkeypatch, add=("CREATE INDEX planted ON human_decisions(destination)",)
    )
    assert "planted" not in schema.build_partition().plain_indexes
    moved = _pins()
    assert (moved[0], moved[1]) == (derived, plain)
    assert moved[2] != ledger


def test_each_index_pin_is_declared_in_the_changelog() -> None:
    """A plain-index set that came with a new `DERIVED_VERSION` is declared
    by that version's marker; any other by **Index update**."""
    derived_issues = {issue for _, issue in PINNED.values()}
    for version, (_, issue) in INDEX_PINNED.items():
        marker = (
            "Derived regeneration required"
            if issue in derived_issues
            else "Index update"
        )
        assert declares(marker, issue), (version, issue)
