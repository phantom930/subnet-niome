"""Unit tests for core/codec.py: commitment payloads `n1|<round_id>|<commit_hash>|<block>-<xt>` and
`n2|...|<namespace>/<repo>` (the miner's Hugging Face repo).

Payloads are untrusted chain data (doc §4.5, plan §3), so decode must be strict.
"""

from __future__ import annotations

import hashlib

import pytest

from niome_subnet.core import codec
from niome_subnet.core.codec import CodecError, Commitment, PayRef

H = "0123456789abcdef" * 4  # 64 lowercase hex chars
H2 = hashlib.sha256(b"other").hexdigest()
NONCE = "00112233445566778899aabbccddeeff"
HOTKEY = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def good(round_id="r0001", h=H, ref="123-4"):
    return f"n1|{round_id}|{h}|{ref}"


# ---------------------------------------------------------------- round trip

@pytest.mark.parametrize("round_id,h,ref", [
    ("r0001", H, PayRef(123, 4)),
    ("r0042", H2, PayRef(0, 0)),
    ("r99999999", "f" * 64, PayRef(999_999_999_999, 999_999)),  # max widths
    ("r12345", "0" * 64, PayRef(1, 999_999)),
])
def test_encode_decode_round_trip(round_id, h, ref):
    payload = codec.encode(round_id, h, ref)
    assert payload == f"n1|{round_id}|{h}|{ref.block}-{ref.xt_index}"
    c = codec.decode(payload)
    assert c == Commitment(round_id=round_id, commit_hash=h, pay_ref=ref)
    assert c.encode() == payload
    assert c.repo is None
    assert len(payload.encode()) <= codec.MAX_N1_BYTES


def test_decode_returns_typed_fields():
    c = codec.decode(good(ref="7-12"))
    assert c.round_id == "r0001"
    assert c.commit_hash == H
    assert c.pay_ref == PayRef(7, 12)
    assert isinstance(c.pay_ref.block, int) and isinstance(c.pay_ref.xt_index, int)
    assert str(c.pay_ref) == "7-12"


# ---------------------------------------------------------------- strict decode

BAD_PAYLOADS = {
    # version tag
    "no_version": f"r0001|{H}|1-2",
    "version_n2": good().replace("n1", "n2", 1),
    "version_N1": good().replace("n1", "N1", 1),
    "version_empty": "|" + good()[3:],
    "version_n1_space": " " + good(),
    # field count / separators
    "three_fields": f"n1|r0001|{H}",
    "five_fields": good() + "|x",
    "trailing_sep": good() + "|",
    "leading_sep": "|" + good(),
    "double_sep": f"n1||r0001|{H}|1-2",
    "empty": "",
    # hash
    "hash_upper": good(h=H.upper()),
    "hash_mixed": good(h="A" + H[1:]),
    "hash_short": good(h=H[:-1]),
    "hash_long": good(h=H + "0"),
    "hash_nonhex": good(h="g" + H[1:]),
    "hash_0x": good(h="0x" + H[2:]),
    "hash_empty": good(h=""),
    # round id
    "rid_no_r": good(round_id="0001"),
    "rid_upper_R": good(round_id="R0001"),
    "rid_short": good(round_id="r001"),
    "rid_long": good(round_id="r123456789"),
    "rid_alpha": good(round_id="r00a1"),
    "rid_sign": good(round_id="r-001"),
    "rid_empty": good(round_id=""),
    # pay ref
    "ref_missing": good(ref=""),
    "ref_no_dash": good(ref="1234"),
    "ref_block_lead0": good(ref="0123-4"),
    "ref_xt_lead0": good(ref="123-04"),
    "ref_block_00": good(ref="00-4"),
    "ref_block_plus": good(ref="+123-4"),
    "ref_block_neg": good(ref="-123-4"),
    "ref_xt_neg": good(ref="123--4"),
    "ref_xt_plus": good(ref="123-+4"),
    "ref_block_huge": good(ref="1" * 13 + "-4"),
    "ref_xt_huge": good(ref="123-1234567"),
    "ref_extra_dash": good(ref="1-2-3"),
    "ref_empty_block": good(ref="-4"),
    "ref_empty_xt": good(ref="123-"),
    "ref_underscore": good(ref="1_000-4"),
    "ref_float": good(ref="1.0-4"),
    "ref_hex": good(ref="0x10-4"),
    "ref_colon": good(ref="123:4"),
    # whitespace anywhere
    "ws_trailing_space": good() + " ",
    "ws_leading_space": " " + good(),
    "ws_inner_space": good(ref="123- 4"),
    "ws_trailing_newline": good() + "\n",
    "ws_crlf": good() + "\r\n",
    "ws_tab": good().replace("|", "\t|", 1),
    "ws_newline_in_rid": f"n1|r0001\n|{H}|1-2",
    "ws_newline_in_hash": f"n1|r0001|{H}\n|1-2",
    "ws_newline_in_ref": good(ref="123-4\n"),
    # non-ascii / unprintable
    "nul": good() + "\x00",
    "nul_inner": good(ref="12\x003-4"),
    "esc": "\x1b" + good(),
    "del": good() + "\x7f",
    "unicode_digit": good(ref="12٣-4"),  # Arabic-Indic three
    "fullwidth_digit": good(ref="１-4"),
    "unicode_hash": good(h="é" + H[1:]),
    "unicode_pipe": good().replace("|", "｜", 1),
    "zero_width": good() + "​",
    # overlong
    "overlong_ascii": good() + "x" * 200,
    "overlong_exact": "n1|r0001|" + "a" * (codec.MAX_N1_BYTES - len("n1|r0001|") + 1),
}


@pytest.mark.parametrize("payload", list(BAD_PAYLOADS.values()), ids=list(BAD_PAYLOADS))
def test_decode_rejects_malformed(payload):
    with pytest.raises(CodecError):
        codec.decode(payload)


@pytest.mark.parametrize("payload", [None, 123, b"n1|r0001|" + H.encode() + b"|1-2", ["n1"]])
def test_decode_rejects_non_text(payload):
    with pytest.raises(CodecError):
        codec.decode(payload)


def test_codec_error_is_value_error():
    # callers that only catch ValueError still treat bad payloads as invalid
    with pytest.raises(ValueError):
        codec.decode("garbage")


@pytest.mark.parametrize("payload", ["é" * 65, "é" * 257, good() + "é", good() + "\ud800"])
def test_non_ascii_is_refused_so_byte_limits_equal_character_counts(payload):
    # Fewer characters than the limit but more bytes, or a lone surrogate (JSON can carry one):
    # all refused as non-ASCII, never a UnicodeEncodeError.
    with pytest.raises(CodecError, match="ASCII"):
        codec.decode(payload)


def test_canonical_zero_values_accepted():
    c = codec.decode(good(ref="0-0"))
    assert c.pay_ref == PayRef(0, 0)


def test_boundary_widths_accepted():
    c = codec.decode(good(round_id="r99999999", ref="999999999999-999999"))
    assert c.round_id == "r99999999"
    assert c.pay_ref == PayRef(999_999_999_999, 999_999)


# ---------------------------------------------------------------- encode guards

@pytest.mark.parametrize("round_id", ["0001", "R0001", "r001", "r123456789", "r0001 ", "", "r0001|x"])
def test_encode_rejects_bad_round_id(round_id):
    with pytest.raises(CodecError):
        codec.encode(round_id, H, PayRef(1, 2))


@pytest.mark.parametrize("h", [H.upper(), H[:-1], H + "0", "z" * 64, "", H[:32] + "|" + H[33:]])
def test_encode_rejects_bad_hash(h):
    with pytest.raises(CodecError):
        codec.encode("r0001", h, PayRef(1, 2))


@pytest.mark.parametrize("ref", [PayRef(-1, 0), PayRef(0, -1), PayRef(10**12, 0), PayRef(0, 10**6)])
def test_encode_rejects_out_of_range_pay_ref(ref):
    with pytest.raises(CodecError):
        codec.encode("r0001", H, ref)


def test_encode_never_emits_something_decode_rejects():
    # Anything encode returns must decode back to the same values.
    for seq in (1, 42, 9999, 10000, 99_999_999):
        rid = codec.round_id_for(seq)
        p = codec.encode(rid, H2, PayRef(seq, seq % 1000))
        c = codec.decode(p)
        assert (c.round_id, c.commit_hash, c.pay_ref) == (rid, H2, PayRef(seq, seq % 1000))


# ---------------------------------------------------------------- n2 payloads and the repo id grammar

REPO = "minera/niome-bundles"
LONG_REPO = "a" * 96 + "/" + "b" * 96  # the longest repo id: the payload needs BigRaw


def test_n2_round_trip():
    payload = codec.encode("r0001", H, PayRef(123, 4), REPO)
    assert payload == f"n2|r0001|{H}|123-4|{REPO}"
    c = codec.decode(payload)
    assert c == Commitment(round_id="r0001", commit_hash=H, pay_ref=PayRef(123, 4), repo=REPO)
    assert c.encode() == payload


def test_n1_is_unchanged_without_repo():
    assert codec.encode("r0001", H, PayRef(123, 4)) == f"n1|r0001|{H}|123-4"
    assert Commitment("r0001", H, PayRef(123, 4)).encode() == f"n1|r0001|{H}|123-4"


def test_the_longest_n2_fits_512_bytes():
    payload = codec.encode("r99999999", H, PayRef(999_999_999_999, 999_999), LONG_REPO)
    assert 128 < len(payload) <= codec.MAX_PAYLOAD_BYTES
    assert codec.decode(payload).repo == LONG_REPO


def test_n1_limit_stays_128_bytes():
    # An n1 payload may not grow to the n2 limit: 129 bytes of an otherwise valid shape is refused.
    padded = good(round_id="r99999999", ref="999999999999-999999")
    assert len(padded) <= codec.MAX_N1_BYTES
    with pytest.raises(CodecError, match="too long"):
        codec.decode(padded + "x" * (codec.MAX_N1_BYTES + 1 - len(padded)))


@pytest.mark.parametrize("payload", [
    f"n2|r0001|{H}|1-2",                        # repo field missing
    f"n2|r0001|{H}|1-2|",                       # empty repo
    f"n2|r0001|{H}|1-2|{REPO}|x",               # '|' inside the repo
    f"n2|r0001|{H}|1-2|https://huggingface.co/{REPO}",
    f"n2|r0001|{H}|1-2|hf://{REPO}",
    f"n2|r0001|{H.upper()}|1-2|{REPO}",
    f"n2|r0001|{H}|01-2|{REPO}",
])
def test_n2_decode_rejects_malformed(payload):
    with pytest.raises(CodecError):
        codec.decode(payload)


@pytest.mark.parametrize("repo", ["", "minera", "https://huggingface.co/a/b", "a/b c"])
def test_encode_rejects_bad_repo(repo):
    # Only repo=None means n1; an empty repo is a bad n2 repo.
    with pytest.raises(CodecError):
        codec.encode("r0001", H, PayRef(1, 2), repo)


GOOD_REPOS = [REPO, "a/b", "A1/b.c_d-e", LONG_REPO, "user/model.v2", "0/9"]


@pytest.mark.parametrize("repo", GOOD_REPOS)
def test_check_repo_id_accepts(repo):
    assert codec.check_repo_id(repo) == repo


BAD_REPOS = {
    "empty": "",
    "no_namespace": "niome",
    "three_parts": "a/b/c",
    "empty_namespace": "/b",
    "empty_name": "a/",
    "url": "https://huggingface.co/a/b",
    "hf_scheme": "hf://a/b",
    "revision": "a/b@main",
    "double_dash": "a/b--c",
    "double_dot": "a/b..c",
    "leading_dot": "a/.b",
    "trailing_dot": "a/b.",
    "leading_dash": "-a/b",
    "too_long": "a/" + "b" * 97,
    "space": "a/b c",
    "non_ascii": "a/bé",
    "newline": "a/b\n",
    "colon": "a/b:c",
    "datasets_prefix_only": "datasets/",
}


@pytest.mark.parametrize("repo", list(BAD_REPOS.values()), ids=list(BAD_REPOS))
def test_check_repo_id_rejects(repo):
    with pytest.raises(CodecError):
        codec.check_repo_id(repo)


def test_bundle_path_is_derived_from_round_hotkey_and_commit_hash():
    hk = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    assert codec.bundle_path("r0001", hk, H) == f"niome/r0001/{hk}/{H}.enc"


async def test_plan_commit_names_the_commitment_field():
    from niome_subnet.core.chain import BtChain, WalletRef

    chain = BtChain.__new__(BtChain)  # plan_commit needs no connection
    chain.wallet_addresses = lambda wallet: ("coldkey", "hotkey")
    n1 = codec.encode("r0001", H, PayRef(123, 4))
    n2 = codec.encode("r0001", H, PayRef(123, 4), LONG_REPO)  # > 128 bytes
    for payload, field in ((n1, f"Raw{len(n1)}"), (n2, "BigRaw")):
        plan = await chain.plan_commit(WalletRef("w", "h"), 1, payload)
        assert plan.effects[0] == f"Commitments.set_commitment(netuid=1, {field}={payload!r})"


def test_commitment_fields_decode_as_the_node_returns_them():
    from niome_subnet.core.chain import decode_commitment_fields

    n1 = codec.encode("r0001", H, PayRef(123, 4))
    n2 = codec.encode("r0001", H, PayRef(123, 4), LONG_REPO)
    # Shapes seen on the subtensor localnet (call args and storage alike).
    assert decode_commitment_fields({"fields": [{f"Raw{len(n1)}": "0x" + n1.encode().hex()}]}) == n1
    assert decode_commitment_fields({"fields": [{"BigRaw": n2}]}) == n2
    assert decode_commitment_fields({"fields": [{"Sha256": "0x" + "ab" * 32}]}) is None


# ---------------------------------------------------------------- PayRef.parse

@pytest.mark.parametrize("text,block,xt", [
    ("0-0", 0, 0),
    ("1-0", 1, 0),
    ("123-4", 123, 4),
    ("999999999999-999999", 999_999_999_999, 999_999),
])
def test_payref_parse_ok(text, block, xt):
    ref = PayRef.parse(text)
    assert ref == PayRef(block, xt)
    assert str(ref) == text  # canonical form round-trips


@pytest.mark.parametrize("text", [
    "", "-", "123", "123-", "-4", "0123-4", "123-04", "+1-2", "1-+2", "-1-2", "1--2",
    "1-2-3", "1 -2", "1- 2", " 1-2", "1-2 ", "1.5-2", "1e3-2", "0x1-2", "1_0-2",
    "1" * 13 + "-0", "0-1234567", "١-2", "1:2", "1|2",
])
def test_payref_parse_rejects(text):
    with pytest.raises(CodecError):
        PayRef.parse(text)


@pytest.mark.parametrize("value", [None, 12, (1, 2), b"1-2"])
def test_payref_parse_rejects_non_text(value):
    with pytest.raises(CodecError):
        PayRef.parse(value)


@pytest.mark.parametrize("text", ["5-3\n", "123-4\n"])
def test_payref_parse_rejects_trailing_newline(text):
    with pytest.raises(CodecError):
        PayRef.parse(text)


def test_payref_is_hashable_and_comparable():
    assert {PayRef(1, 2), PayRef(1, 2)} == {PayRef(1, 2)}
    assert PayRef(1, 2) != PayRef(2, 1)


# ---------------------------------------------------------------- commit_hash / bundle_hash

def _independent_commit_hash(bundle_hex: str, hotkey: str, nonce_hex: str) -> str:
    return hashlib.sha256(bytes.fromhex(bundle_hex) + hotkey.encode("utf-8")
                          + bytes.fromhex(nonce_hex)).hexdigest()


@pytest.mark.parametrize("bundle_hex,hotkey,nonce", [
    (H, HOTKEY, NONCE),
    (hashlib.sha256(b"bundle.tar").hexdigest(), HOTKEY, "f" * 32),
    ("0" * 64, "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty", "0" * 32),
])
def test_commit_hash_matches_spec(bundle_hex, hotkey, nonce):
    got = codec.commit_hash(bundle_hex, hotkey, nonce)
    assert got == _independent_commit_hash(bundle_hex, hotkey, nonce)
    assert len(got) == 64 and got == got.lower()


def test_commit_hash_uses_raw_bytes_not_hex_text():
    # Hashing the hex strings instead of their bytes would give a different digest.
    text_variant = hashlib.sha256((H + HOTKEY + NONCE).encode()).hexdigest()
    assert codec.commit_hash(H, HOTKEY, NONCE) != text_variant


def test_commit_hash_known_vector():
    # Precomputed: sha256(bytes(range(32)) || b"hk" || bytes(range(16)))
    bundle_hex = bytes(range(32)).hex()
    nonce_hex = bytes(range(16)).hex()
    expected = hashlib.sha256(bytes(range(32)) + b"hk" + bytes(range(16))).hexdigest()
    assert codec.commit_hash(bundle_hex, "hk", nonce_hex) == expected


def test_commit_hash_binds_every_input():
    base = codec.commit_hash(H, HOTKEY, NONCE)
    assert codec.commit_hash(H2, HOTKEY, NONCE) != base
    assert codec.commit_hash(H, HOTKEY[:-1] + "Z", NONCE) != base
    assert codec.commit_hash(H, HOTKEY, NONCE[:-1] + "0") != base
    # deterministic
    assert codec.commit_hash(H, HOTKEY, NONCE) == base


def test_commit_hash_is_usable_in_payload():
    ch = codec.commit_hash(H, HOTKEY, NONCE)
    assert codec.decode(codec.encode("r0001", ch, PayRef(5, 1))).commit_hash == ch


@pytest.mark.parametrize("bundle_hex", [H.upper(), H[:-1], H + "00", "x" * 64, ""])
def test_commit_hash_rejects_bad_bundle_hash(bundle_hex):
    with pytest.raises(CodecError):
        codec.commit_hash(bundle_hex, HOTKEY, NONCE)


@pytest.mark.parametrize("nonce", [NONCE.upper(), NONCE[:-1], NONCE + "00", "g" * 32, "", H])
def test_commit_hash_rejects_bad_nonce(nonce):
    with pytest.raises(CodecError):
        codec.commit_hash(H, HOTKEY, nonce)


@pytest.mark.parametrize("bundle_hex,nonce", [(H + "\n", NONCE), (H, NONCE + "\n")])
def test_commit_hash_rejects_trailing_newline(bundle_hex, nonce):
    with pytest.raises(CodecError):
        codec.commit_hash(bundle_hex, HOTKEY, nonce)


def test_commit_hash_unicode_hotkey_is_utf8():
    hk = "hötkey"
    assert codec.commit_hash(H, hk, NONCE) == _independent_commit_hash(H, hk, NONCE)


def test_bundle_hash_and_file_hash_agree(tmp_path):
    data = b"\x00bundle" * 300_000  # > 1 MiB to cross the chunk boundary
    p = tmp_path / "bundle.tar"
    p.write_bytes(data)
    expected = hashlib.sha256(data).hexdigest()
    assert codec.bundle_hash(data) == expected
    assert codec.file_hash(p) == expected
    assert codec.file_hash(str(p)) == expected


def test_file_hash_empty_file(tmp_path):
    p = tmp_path / "empty"
    p.write_bytes(b"")
    assert codec.file_hash(p) == hashlib.sha256(b"").hexdigest()


# ---------------------------------------------------------------- round_id_for

@pytest.mark.parametrize("seq,rid", [
    (0, "r0000"),
    (1, "r0001"),
    (42, "r0042"),
    (9999, "r9999"),
    (10000, "r10000"),
    (99_999_999, "r99999999"),
])
def test_round_id_for(seq, rid):
    assert codec.round_id_for(seq) == rid
    # every id it produces is accepted by the strict decoder
    assert codec.decode(good(round_id=rid)).round_id == rid


@pytest.mark.parametrize("seq", [-1, -9999, 100_000_000, 10**12])
def test_round_id_for_out_of_range(seq):
    with pytest.raises(CodecError):
        codec.round_id_for(seq)


def test_round_ids_are_distinct_and_ordered_for_four_digit_range():
    ids = [codec.round_id_for(s) for s in range(1, 10000, 97)]
    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)
