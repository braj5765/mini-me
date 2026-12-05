"""Local masking of other people's details (D3a, then D3b; decisions 5.14 pts 2 and 4, 5.16, 5.17 pt 3).

Everything here runs in this process, with no model call, before anything is stored and before anything goes to a
provider. What is replaced, and by what:

| Kind    | Token                      | Examples                                                          |
|---------|----------------------------|-------------------------------------------------------------------|
| phone   | `[phone 1]`                | +91 98765 43210, 098765-43210                                      |
| email   | `[email 1]`                | priya@example.com                                                  |
| id      | `[id 1]`                   | UPI ids, Aadhaar / card / account numbers, PAN, IFSC, roll numbers |
| address | `[address 1]`              | "Flat 402, Sunrise Apartments, 14 MG Road, 560001"                 |
| link    | `[link 1: drive.google.com]` | any URL: only the domain is kept                                 |
| name    | `Person A`, `Person B` ... | other people's names (see the limits below)                        |

Kept as they are: organisation, place and event names, dates, times, amounts.

Tokens are VALUE-STABLE inside one thread (5.17 pt 3): the same value always gets the same token, a different value a
different one, so "call [phone 1]" -> "call [phone 2]" is visible as a fact edit without showing either number. A
thread's state (token -> real value) is a `MaskState`; the share and Telegram flows keep one per message, encrypted
(app/privacy/mapping.py), never sent to a model, deleted with the third-party text under the 7-day rule.

Masking is idempotent: tokens already in the text are left alone.

NAMES: detection is local and rule-based, not an LLM and not a name database of the world. A name is masked when it
is (a) one of the user's known contacts (decrypted sender-tag labels), or a name already seen in this thread;
(b) written Capitalised and in the built-in list of common first names and surnames; or (c) Capitalised right after a
greeting / title / "ask" / "call" ... or right before "said" / "asked" / "will" ..., or a Capitalised vocative at the
start of a sentence ("Priya, can you ..."). Capitalised words that are none of these (Ranchi, Diwali, Auditorium)
are left alone, because organisation, place and event names must stay. The cost: an uncommon name with no such cue
slips through. That is why every message logs a masked count by kind, and why the masking spot-check in the tests
reports what the rules miss. Known limit, flagged, not decided.
"""
import hashlib
import hmac
import re
from dataclasses import dataclass, field
from typing import Iterable

from app.config import get_settings

KINDS = ("phone", "email", "id", "address", "link", "name")

# ------------------------------------------------------------------------------------------------ patterns
_URL = re.compile(
    r"""(?ix)
    (?<![\w@])
    (?:
        (?:https?://|www\.)[^\s<>"'()\[\]]+                      # with a scheme or www.
      |
        (?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+
        (?:com|in|org|net|edu|io|co|me|app|ly|gl|link|dev|ai|xyz|info|ac\.in|co\.in|gov\.in|be)
        (?:/[^\s<>"'()\[\]]*)?                                    # bare domain, optional path
    )
    (?![\w@])
    """)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_UPI = re.compile(r"(?<![\w.])[A-Za-z0-9._\-]{2,}@[A-Za-z][A-Za-z0-9]{1,}\b(?!\.[A-Za-z])")   # name@okicici, no dot after
_AADHAAR_OR_CARD = re.compile(r"(?<![\w\d])(?:\d{4}[ \-]\d{4}[ \-]\d{4}(?:[ \-]\d{4})?)(?![\w\d])")
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_IFSC = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
_PHONE_CANDIDATE = re.compile(r"(?<![\w@])(\+?\(?\d[\d\s().\-]{5,}\d)(?![\w])")
_LONG_DIGITS = re.compile(r"(?<![\w.,])\d{9,18}(?![\w])")                                      # account numbers etc.
_ALNUM_ID = re.compile(r"\b(?=[A-Za-z\-/]*\d)(?=[\d\-/]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9\-/]{5,19}\b")   # roll numbers
_ADDRESS_FLAT = re.compile(
    r"(?i:\b(?:flat|house|plot|door|h\.?\s?no\.?|apt|apartment))\s*(?:(?i:no)\.?\s*)?\#?\s*[\w/\-]+"       # Flat 402
    r"(?:\s*,\s*[A-Z0-9][A-Za-z0-9/\-']*(?:[ ][A-Z0-9][A-Za-z0-9/\-']*){0,3}){0,4}")             # , Sunrise Apartments, 14 MG Road, Ranchi 834001
_STREET_WORD = (r"(?i:road|rd|street|st|lane|ln|marg|nagar|colony|sector|block|layout|apartments?|society|enclave|"
                r"cross|main|avenue|ave|chowk|bazaar|bazar|extension|phase|residency|heights|towers?)")
_ADDRESS_STREET = re.compile(
    r"\b\d{1,5}[A-Za-z]?(?:[/\-]\d{1,4}[A-Za-z]?)?,?\s+(?:[A-Z][\w.'\-]*\s+){0,4}" + _STREET_WORD + r"\b"
    r"(?:\s*,\s*[A-Z][\w'\-]*(?:\s[A-Z][\w'\-]*){0,2}){0,2}(?:\s*[,\-]?\s*[1-9]\d{5})?")
_PIN = re.compile(r"(?i)\b(?:pin(?:code)?|zip)\s*:?\s*[1-9]\d{5}\b")

_DATE_LIKE = re.compile(r"^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})$")

# Already-masked pieces, kept as they are (idempotence): numbered tokens, old unnumbered ones, pseudonyms.
_EXISTING = re.compile(
    r"\[(?:phone|email|id|address) \d+\]|\[link(?: \d+)?: [^\]\n]{1,80}\]|\[(?:PHONE|EMAIL)\]|\bPerson [A-Z]{1,2}\b")

_SENTINEL = "\x00{}\x00"
_SENTINEL_RE = re.compile(r"\x00(\d+)\x00")

# ------------------------------------------------------------------------------------------------ names
_TITLE = re.compile(r"[A-Z][a-z]{1,}(?:['’][a-z]+)?|[A-Z][a-z]+-[A-Z][a-z]+")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*|\x00\d+\x00|[^\sA-Za-z\x00]+|\s+")

_CUE_BEFORE = frozenset("""hi hii hello hey dear namaste namaskar thanks thankyou regards cc ask tell ping call
 mr mrs ms miss dr prof sir madam maam mam bhaiya bhai didi uncle aunty aunt told inform informed met
 with ring meet contact remind message msg whatsapp text give""".split())
_CUE_AFTER = frozenset("""said says asked told will wants wanted has had called mentioned replied confirmed texted
 messaged coming joining ji sir madam bhaiya didi can could would should please""".split())

# Words that are never a person's name here: sentence starters, days, months, places and organisations the twin needs.
_KEEP = frozenset(w.lower() for w in """I I'm I'll I've I'd Ok Okay Yes No Yeah Hi Hello Hey Dear Thanks Thank Please Sorry
 Sure Also And But Or So If When Where What Why How Who Which That This These Those The A An We You They He She It My Our
 Your Their His Her Its Can Could Would Should Will Shall May Might Must Do Does Did Have Has Had Is Are Was Were Be
 Monday Tuesday Wednesday Thursday Friday Saturday Sunday Mon Tue Wed Thu Fri Sat Sun
 January February March April June July August September October November December Jan Feb Mar Apr Jun Jul Aug Sep Oct Nov Dec
 Diwali Holi Eid Christmas Navratri Onam Pongal Dussehra Ganesh Durga Puja Fest Festival Day Week Weekend Today Tomorrow
 Yesterday Tonight Morning Evening Afternoon Night Noon Midnight
 India Indian Delhi Mumbai Kolkata Chennai Bengaluru Bangalore Hyderabad Pune Ahmedabad Jaipur Lucknow Ranchi Patna
 Jamshedpur Bhopal Indore Kochi Goa Noida Gurgaon Gurugram Chandigarh Ajmer Dhanbad Bokaro
 IIM IIT NIT BITS MBA BBA CAT GMAT WhatsApp Telegram Gmail Google Zoom Teams Meet Drive Docs Sheets Slides Excel Word
 PowerPoint Instagram LinkedIn YouTube Facebook Twitter Insta Uber Ola Swiggy Zomato Amazon Flipkart Paytm PhonePe GPay UPI
 Auditorium Hall Room Lab Library Canteen Mess Campus Hostel Block Building Gate Ground Court Stage Seminar Conference
 Committee Club Society Team Department Dept Office Admin Academic Cultural Sports Placement Council Cell Chapter
 Rs INR USD Re Sir Madam Maam Mam Mr Mrs Ms Miss Dr Prof Professor Uncle Aunty Bhaiya Bhai Didi Ji
 Monday's Friday's Event Events Workshop Session Meeting Call Class Classes Exam Exams Test Quiz Assignment Project Report
 Notice Update Reminder Agenda Minutes Budget Fund Funds Sponsor Sponsors Registration Form Link Photo Photos Video Videos
 Register Confirm Confirmed Cancel Cancelled Reply Message Messages Group Groups Chat Draft Okay Ok Fine Great Good Nice Thanks
 All Everyone Everybody Guys Folks Friends Team Best Regards Warm Kind Cheers Sincerely Yours Truly Hope Hoping Happy Congratulations Welcome Note NB PS""".split())

_COMMON_FIRST = frozenset(w.lower() for w in """Aarav Aarti Aaditya Abhay Abhishek Aditi Aditya Aishwarya Ajay Ajit Akash Akhil Akshay Alok Aman Amar
 Amit Amita Amrita Anand Ananya Anil Anita Anjali Ankit Ankita Ankur Anshul Anup Anurag Anusha Aparna Arjun Arnav Aryan
 Arun Aruna Asha Ashish Ashok Ashwin Atul Avni Ayesha Ayush Bhavna Bhavya Chandra Chetan Deepa Deepak Deepika Dev Devika
 Dhruv Dinesh Divya Esha Farhan Gaurav Gautam Geeta Girish Gopal Gunjan Harsh Harshita Hemant Himani Hina Imran Isha
 Ishaan Ishita Jaya Jayant Jiya Kabir Kajal Kamal Kanika Karan Kartik Kavita Kavya Keshav Kiran Komal Krishna Kriti
 Kunal Lakshmi Lalit Lata Madhav Mahesh Manish Manoj Mansi Mayank Meena Meera Megha Mihir Mohan Mohit Mukesh Muskan
 Nandini Naveen Neeraj Neha Nidhi Nikhil Nikita Nisha Nitin Nitish Om Pallavi Pankaj Parth Pooja Poonam Prachi
 Pradeep Prakash Pranav Prateek Preeti Priya Priyanka Pulkit Rahul Raj Rajat Rajesh Rajiv Rakesh Ram Ramesh Ranjan
 Rashmi Ravi Rekha Rhea Riya Rohan Rohit Roshni Ruchi Rupali Sachin Sagar Sahil Sakshi Saloni Sameer Sanjay Sanjana
 Sanya Sapna Sarita Saurabh Shailesh Shalini Shreya Shruti Shubham Siddharth Simran Sneha Sonal Sonia Sourav Srishti
 Subhash Sudhir Sumit Sunil Sunita Suresh Sushil Swati Tanvi Tanya Tarun Tejas Tushar Uday Uma Umesh Vaibhav Varun Vedant
 Veena Vijay Vikas Vikram Vimal Vinay Vineet Vishal Vishnu Vivek Yash Yogesh Zoya Zara Zubin
 Alice Amy Anna Ben Bob Carol Charlie Chris Daniel David Emily Emma George Henry Jack James Jane Jennifer John Julia
 Laura Linda Mary Michael Nancy Paul Peter Robert Sarah Susan Thomas Tom""".split())
_COMMON_SURNAME = frozenset(w.lower() for w in """Sharma Singh Kumar Gupta Verma Patel Reddy Iyer Iyengar Nair Menon Khan Das Roy Ghosh Banerjee
 Mukherjee Chatterjee Bose Sen Dutta Mishra Pandey Tiwari Dubey Shukla Yadav Jha Chauhan Rathore Rajput Thakur Joshi
 Kulkarni Deshmukh Patil Pawar Jadhav Shinde Kapoor Malhotra Khanna Mehra Mehta Shah Desai Trivedi Bhatt Agarwal
 Aggarwal Goyal Jain Bansal Garg Saxena Srivastava Chaudhary Choudhary Naidu Rao Pillai Gowda Hegde Shetty Kaur Ahuja
 Arora Bajaj Chopra Dhawan Sethi Sinha Prasad Mahato Oraon Munda Kujur""".split())


@dataclass
class MaskResult:
    text: str
    counts: dict[str, int] = field(default_factory=dict)       # by kind, for THIS call (values masked, repeats included)

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def person_label(index: int) -> str:
    """0 -> 'Person A', 25 -> 'Person Z', 26 -> 'Person AA'."""
    s, n = "", index
    while True:
        s = chr(ord("A") + n % 26) + s
        n = n // 26 - 1
        if n < 0:
            break
    return f"Person {s}"


def _norm_key(kind: str, value: str) -> str:
    if kind == "phone":
        digits = re.sub(r"\D", "", value)
        return digits[-10:] if len(digits) >= 10 else digits
    if kind == "email":
        return value.strip().lower()
    if kind == "id":
        return re.sub(r"[\s\-]", "", value).upper()
    if kind == "link":
        return re.sub(r"^https?://", "", value.strip().lower()).rstrip("/.,;:!?)")
    if kind == "address":
        return " ".join(re.sub(r"[,.\n]", " ", value).lower().split())
    return " ".join(value.lower().split())


def _link_domain(value: str) -> str:
    v = re.sub(r"^(?:https?://)", "", value.strip(), flags=re.I)
    v = re.sub(r"^www\.", "", v, flags=re.I)
    return re.split(r"[/?#]", v, 1)[0].lower().rstrip(".,;:!?)") or "link"


def _is_phone(candidate: str) -> bool:
    s = candidate.strip()
    if _DATE_LIKE.match(s):
        return False
    digits = re.sub(r"\D", "", s)
    if s.startswith("+"):
        return 8 <= len(digits) <= 15
    if s.isdigit() and len(digits) >= 11:        # one unbroken run: only 0 / 91 + a 10-digit number is a phone; else an account number
        return (len(digits) == 11 and digits[0] == "0") or (len(digits) == 12 and digits.startswith("91"))
    return 10 <= len(digits) <= 15


class MaskState:
    """One thread's value <-> token table. `items` keep the real values: this object is encrypted before it is stored
    (app/privacy/mapping.py) and never leaves the server."""

    def __init__(self, data: dict | None = None):
        data = data or {}
        self.items: list[dict] = list(data.get("items", []))      # {"kind","key","token","original"}
        self._by_key = {(i["kind"], i["key"]): i for i in self.items}
        self.counters: dict[str, int] = dict(data.get("counters", {}))

    def to_dict(self) -> dict:
        return {"v": 1, "counters": self.counters, "items": self.items}

    def token_for(self, kind: str, original: str, key: str | None = None, *, alias_of: str | None = None) -> str:
        key = key if key is not None else _norm_key(kind, original)
        hit = self._by_key.get((kind, key))
        if hit:
            return hit["token"]
        if alias_of is not None and (kind, alias_of) in self._by_key:     # same person written another way
            token = self._by_key[(kind, alias_of)]["token"]
            item = {"kind": kind, "key": key, "token": token, "original": original, "alias": True}
        else:
            n = self.counters.get(kind, 0)
            self.counters[kind] = n + 1
            if kind == "name":
                token = person_label(n)
            elif kind == "link":
                token = f"[link {n + 1}: {_link_domain(original)}]"
            else:
                token = f"[{kind} {n + 1}]"
            item = {"kind": kind, "key": key, "token": token, "original": original}
        self.items.append(item)
        self._by_key[(kind, key)] = item
        return item["token"]

    def known_name_words(self) -> set[str]:
        out: set[str] = set()
        for i in self.items:
            if i["kind"] == "name":
                out.update(w for w in re.split(r"\s+", i["key"]) if len(w) >= 3)
        return out

    def find_name_key(self, words: list[str]) -> str | None:
        """An existing person this name refers to: the same full name, or a lone first / last name that is unique."""
        full = " ".join(w.lower() for w in words)
        if ("name", full) in self._by_key:
            return full
        if len(words) == 1:
            w = words[0].lower()
            matches = {i["token"]: i["key"] for i in self.items
                       if i["kind"] == "name" and w in i["key"].split() and not i.get("alias")}
            if len(matches) == 1:
                return next(iter(matches.values()))
        return None

    def reveal(self, text: str) -> tuple[str, list[str]]:
        """Put the real values back (for the signed-in user's own screen only). Returns (text, tokens that appear in
        the text but are not in this table: left as they are, never guessed)."""
        if not text:
            return text, []
        originals: dict[str, str] = {}
        for i in self.items:
            if not i.get("alias") or i["token"] not in originals:
                originals.setdefault(i["token"], i["original"])
        out = text
        for token in sorted(originals, key=len, reverse=True):
            if token.startswith("Person "):
                out = re.sub(rf"\b{re.escape(token)}\b", lambda _m, o=originals[token]: o, out)
            else:
                out = out.replace(token, originals[token])
        unknown = []
        for m in _EXISTING.finditer(out):
            if m.group(0) not in originals and m.group(0) not in unknown:
                unknown.append(m.group(0))
        return out, unknown


class Masker:
    """Masks text against one thread's `MaskState` (new values get the next token; repeats reuse theirs)."""

    def __init__(self, state: MaskState | None = None, *, known_names: Iterable[str] = (),
                 own_names: Iterable[str] | None = None, keep_terms: Iterable[str] | None = None, mask_names: bool = True):
        s = get_settings()
        self._mask_names = mask_names
        self.state = state or MaskState()
        self._known = {w.lower() for n in known_names for w in re.split(r"[\s,]+", n or "") if len(w) >= 3}
        own = own_names if own_names is not None else [x for x in re.split(r"[,\s]+", s.own_names) if x]
        self._own = {n.lower() for n in own}
        keep = keep_terms if keep_terms is not None else [x for x in re.split(r"[,\s]+", s.keep_terms) if x]
        self._keep = _KEEP | {k.lower() for k in keep}

    # ------------------------------------------------------------------------------------------------ main
    def mask(self, text: str | None) -> MaskResult:
        if not text:
            return MaskResult(text or "", {})
        counts: dict[str, int] = {}
        sentinels: list[str] = []

        def put(token: str) -> str:
            sentinels.append(token)
            return _SENTINEL.format(len(sentinels) - 1)

        def sub(pattern: re.Pattern, kind: str, s: str, accept=lambda v: True, trim: bool = False) -> str:
            def repl(m: re.Match) -> str:
                value = m.group(1) if m.groups() else m.group(0)
                if not accept(value):
                    return m.group(0)
                tail = ""
                if trim:                                            # keep sentence punctuation outside the value
                    stripped = value.rstrip(".,;:!?)")
                    tail, value = value[len(stripped):], stripped
                counts[kind] = counts.get(kind, 0) + 1
                return put(self.state.token_for(kind, value)) + tail
            return pattern.sub(repl, s)

        s = _EXISTING.sub(lambda m: put(m.group(0)), text)           # leave existing tokens alone
        s = sub(_EMAIL, "email", s)                                  # before links: an email's domain is not a link
        s = sub(_URL, "link", s, trim=True)
        s = sub(_UPI, "id", s)
        s = self._addresses(s, counts, put)
        s = sub(_IFSC, "id", s)
        s = sub(_PAN, "id", s)
        s = sub(_AADHAAR_OR_CARD, "id", s)
        s = sub(_PHONE_CANDIDATE, "phone", s, accept=_is_phone)
        s = sub(_LONG_DIGITS, "id", s)
        s = sub(_ALNUM_ID, "id", s, accept=self._looks_like_id)
        if self._mask_names:
            s = self._names(s, counts, put)
        out = _SENTINEL_RE.sub(lambda m: sentinels[int(m.group(1))], s)
        return MaskResult(out, counts)

    # ------------------------------------------------------------------------------------------------ helpers
    @staticmethod
    def _looks_like_id(v: str) -> bool:
        """Letters AND digits, 6+ characters: 24MBA045, BM2025123. Not times (5pm), ordinals (10th), years (2025-26),
        and not a [token]."""
        if re.fullmatch(r"\d{1,2}(?:st|nd|rd|th)|\d{1,2}(?::\d{2})?\s?(?:am|pm)|\d{4}[-/]\d{2,4}", v, re.I):
            return False
        letters, digits = sum(c.isalpha() for c in v), sum(c.isdigit() for c in v)
        return letters >= 2 and digits >= 2 and len(v) >= 6

    def _addresses(self, s: str, counts: dict, put) -> str:
        def repl(m: re.Match) -> str:
            value = m.group(0).rstrip(" ,.-")
            tail = m.group(0)[len(value):]
            counts["address"] = counts.get("address", 0) + 1
            return put(self.state.token_for("address", value)) + tail
        for pat in (_ADDRESS_FLAT, _ADDRESS_STREET, _PIN):
            s = pat.sub(repl, s)
        return s

    def _is_keep(self, word: str) -> bool:
        w = word.lower().rstrip("'’s") if word.lower().endswith(("'s", "’s")) else word.lower()
        return w in self._keep

    def _names(self, s: str, counts: dict, put) -> str:
        parts = _WORD_RE.findall(s)
        word_idx = [i for i, p in enumerate(parts) if p[:1].isalpha()]
        state_words = self.state.known_name_words()
        flagged: dict[int, str] = {}                     # index in `parts` -> why: known | list | cue

        def word(k: int) -> str:
            return parts[word_idx[k]] if 0 <= k < len(word_idx) else ""

        def sentence_start(k: int) -> bool:
            if k == 0:
                return True
            return bool(re.search(r"[.!?\n]", "".join(parts[word_idx[k - 1] + 1:word_idx[k]])))

        for k, i in enumerate(word_idx):
            w = parts[i]
            lw = re.sub(r"['’]s$", "", w).lower()
            if lw in self._own or self._is_keep(w):
                continue
            titled = bool(_TITLE.fullmatch(w))
            if lw in self._known or lw in state_words:    # the user's contacts and people already in this thread: any case
                if len(lw) >= 3 and (titled or w.islower()):
                    flagged[i] = "known"
                continue
            if not titled:
                continue
            nxt = parts[i + 1] if i + 1 < len(parts) else ""
            if lw in _COMMON_FIRST or lw in _COMMON_SURNAME:
                flagged[i] = "list"
            elif word(k - 1).lower() in _CUE_BEFORE:
                flagged[i] = "cue"
            elif word(k + 1).lower() in _CUE_AFTER and not sentence_start(k):
                flagged[i] = "cue"
            elif sentence_start(k) and nxt.startswith(","):  # "Priya, can you ..."
                flagged[i] = "cue"

        # "Zorawar and Ishaan": a Capitalised word joined by and / & to a flagged name is a name too (repeat until stable)
        changed = True
        while changed:
            changed = False
            for k, i in enumerate(word_idx):
                if i not in flagged:
                    continue
                for step in (2, -2):
                    j = k + step
                    if 0 <= j < len(word_idx) and word_idx[j] not in flagged and word(k + step // 2).lower() in ("and", "&"):
                        cand = parts[word_idx[j]]
                        lc = re.sub(r"['’]s$", "", cand).lower()
                        if _TITLE.fullmatch(cand) and not self._is_keep(cand) and lc not in self._own:
                            flagged[word_idx[j]] = "cue"
                            changed = True

        # A flagged word, plus the flagged or Capitalised word right after it (Rahul Sharma, Aarav Bhatnagar), is one person.
        out = list(parts)
        used: set[int] = set()
        for k, i in enumerate(word_idx):
            if i not in flagged or i in used:
                continue
            group = [i]
            m = k
            while m + 1 < len(word_idx) and len(group) < 3 and word_idx[m + 1] == word_idx[m] + 2 \
                    and parts[word_idx[m] + 1] == " ":
                j = word_idx[m + 1]
                cand = parts[j]
                if j in flagged or (_TITLE.fullmatch(cand) and not self._is_keep(cand) and len(cand) >= 3
                                    and not sentence_start(m + 1)
                                    and re.sub(r"['’]s$", "", cand).lower() not in self._own
                                    and flagged[group[0]] != "cue_only"):
                    group.append(j)
                    m += 1
                else:
                    break
            used.update(group)
            words = [re.sub(r"['’]s$", "", parts[g]) for g in group]
            last = parts[group[-1]]
            possessive = last[-2:] if last.lower().endswith(("'s", "’s")) else ""
            key = " ".join(w.lower() for w in words)
            alias = self.state.find_name_key(words)
            token = self.state.token_for("name", " ".join(words), key,
                                         alias_of=alias if alias and alias != key else None)
            counts["name"] = counts.get("name", 0) + 1
            out[group[0]] = put(token) + possessive
            for g in group[1:]:
                out[g] = ""
                out[g - 1] = ""                           # the space between the words
        return "".join(out)


# ------------------------------------------------------------------------------------------------ convenience
def mask_text(text: str | None, *, known_names: Iterable[str] = (), names: bool = True) -> str | None:
    """Stateless masking of one text (tokens numbered inside this text only). For text with no thread: self-model
    lines, tag labels, defence in depth in the event writer. Idempotent."""
    if not text:
        return text
    return Masker(known_names=known_names, mask_names=names).mask(text).text


def count_tokens(text: str | None) -> dict[str, int]:
    """Masked items present in already-masked text, by kind (distinct tokens counted once per occurrence)."""
    counts: dict[str, int] = {}
    for m in _EXISTING.finditer(text or ""):
        t = m.group(0)
        kind = "name" if t.startswith("Person") else "phone" if "phone" in t.lower() else \
            "email" if "email" in t.lower() else "link" if t.startswith("[link") else "id" if t.startswith("[id") else \
            "address"
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def normalise_identifier(identifier: str) -> str:
    """Normalise a contact handle so the same person always maps to the same pseudonym."""
    s = identifier.strip().lower()
    if "@" in s:
        return s
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 8:  # phone: compare on the last 10 digits (ignores +91 / 0 prefixes)
        return "tel:" + digits[-10:]
    return s


def pseudonymise(identifier: str, kind: str = "contact") -> str:
    """Stable, non-reversible label like 'contact-3fa91c2b'. Needs PSEUDONYM_KEY; keep it backed up."""
    key = get_settings().pseudonym_key.encode()
    digest = hmac.new(key, normalise_identifier(identifier).encode(), hashlib.sha256).hexdigest()
    return f"{kind}-{digest[:8]}"
