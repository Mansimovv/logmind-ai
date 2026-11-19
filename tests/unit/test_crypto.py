import pytest

from app.core.crypto import CryptoConfigError, DecryptionError, SecretBox, generate_key


def test_roundtrip_with_associated_data() -> None:
    box = SecretBox.from_spec(f"k1:{generate_key()}")
    token = box.encrypt_json({"token": "glsa_abc"}, associated_data=b"conn:1")

    assert b"glsa_abc" not in token
    assert box.decrypt_json(token, associated_data=b"conn:1") == {"token": "glsa_abc"}


def test_ciphertext_moved_to_another_row_fails() -> None:
    box = SecretBox.from_spec(f"k1:{generate_key()}")
    token = box.encrypt(b"secret", associated_data=b"conn:1")

    with pytest.raises(DecryptionError, match="authentication"):
        box.decrypt(token, associated_data=b"conn:2")


def test_tampered_ciphertext_fails() -> None:
    box = SecretBox.from_spec(f"k1:{generate_key()}")
    token = bytearray(box.encrypt(b"secret", associated_data=b"a"))
    token[-1] ^= 0x01

    with pytest.raises(DecryptionError):
        box.decrypt(bytes(token), associated_data=b"a")


def test_rotation_keeps_old_ciphertexts_readable_and_encrypts_with_new_key() -> None:
    old_key, new_key = generate_key(), generate_key()
    old_box = SecretBox.from_spec(f"old:{old_key}")
    legacy = old_box.encrypt(b"legacy", associated_data=b"a")

    rotated = SecretBox.from_spec(f"new:{new_key},old:{old_key}")

    assert rotated.decrypt(legacy, associated_data=b"a") == b"legacy"
    assert rotated.key_id_of(rotated.encrypt(b"fresh", associated_data=b"a")) == "new"


def test_unknown_key_id_is_rejected() -> None:
    token = SecretBox.from_spec(f"gone:{generate_key()}").encrypt(b"x", associated_data=b"a")

    with pytest.raises(DecryptionError, match="unknown key 'gone'"):
        SecretBox.from_spec(f"k1:{generate_key()}").decrypt(token, associated_data=b"a")


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("", "at least one"),
        ("nokeyid", "key_id:base64key"),
        ("k1:c2hvcnQ=", "32 bytes"),
        ("k1:!!!notbase64!!!", "32 bytes|base64"),
    ],
)
def test_invalid_key_specs(spec: str, message: str) -> None:
    with pytest.raises(CryptoConfigError, match=message):
        SecretBox.from_spec(spec)


def test_duplicate_key_ids_rejected() -> None:
    key = generate_key()
    with pytest.raises(CryptoConfigError, match="duplicate"):
        SecretBox.from_spec(f"a:{key},a:{key}")
