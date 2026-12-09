import hashlib

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from uploads.storage import get_private_clinical_storage


def store_pdf_artifacts(path, documents):
    storage = get_private_clinical_storage()
    artifacts = {}
    created = []
    try:
        for audience, content in documents.items():
            checksum = hashlib.sha256(content).hexdigest()
            key = f"{path}/{audience}-{checksum}.pdf"
            if storage.exists(key):
                read_pdf_artifact({"key": key, "sha256": checksum})
            else:
                saved = storage.save(key, ContentFile(content))
                created.append(saved)
                if saved != key:
                    raise ValidationError("The signed report could not be stored at its reserved key.")
            artifacts[audience] = {"key": key, "sha256": checksum, "size": len(content)}
    except Exception:
        for key in created:
            storage.delete(key)
        raise
    return artifacts


def read_pdf_artifact(artifact):
    try:
        with get_private_clinical_storage().open(artifact["key"], "rb") as source:
            content = source.read()
    except OSError as exc:
        raise ValidationError("The signed report file is unavailable.") from exc
    if hashlib.sha256(content).hexdigest() != artifact["sha256"]:
        raise ValidationError("The signed report failed its integrity check.")
    return content
