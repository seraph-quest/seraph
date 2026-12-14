"""Closed models and strict metadata parsing kept for historical audio staging.

#1484 removed the retired OpenRouter metadata producer (selection, staging and
review); the startup cleanup of settled historical rows is covered in
tests/test_audio_documentary_cleanup.py.
"""
import pytest
from pydantic import ValidationError

from src.model_fabric import audio_documentation as doc


def test_closed_metadata_selection_scope():
    with pytest.raises(ValidationError):doc.SelectMetadataCredential.model_validate({'action':'select_existing_management_credential','vault_key_name':'owned','expected_audio_profile_hash':'a'*64,'operation_scope':'inference','approved':True})

def test_reject_ambiguous_nonfinite_metadata():
    for raw in [b'{"data":{},"data":{"is_management_key":true}}',b'{"price":NaN}']:
        with pytest.raises(doc.DocumentationError,match='json_invalid'):doc.strict_json(raw)
