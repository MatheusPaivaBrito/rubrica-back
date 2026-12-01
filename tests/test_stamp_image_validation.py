from base64 import b64encode
from io import BytesIO

import pytest
from PIL import Image
from pydantic import ValidationError

from core_api.modules.signature_request.workflow_schema import (
    StampCustomization,
    WorkspaceStampLogoUpdate,
)


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "GIF"])
@pytest.mark.parametrize("branch_only", [False, True], ids=["full-settings", "branch-logo"])
def test_stamp_upload_checks_real_image_format(image_format, branch_only):
    output = BytesIO()
    Image.new("RGB", (16, 12), "red").save(output, format=image_format)
    data_url = "data:image/png;base64," + b64encode(output.getvalue()).decode()
    schema = WorkspaceStampLogoUpdate if branch_only else StampCustomization
    kwargs = {"expected_revision": "a" * 64} if branch_only else {}
    kwargs["logo_png_data_url"] = data_url

    if image_format == "PNG":
        assert schema(**kwargs).logo_png_data_url.startswith("data:image/png;base64,")
    else:
        with pytest.raises(ValidationError, match="PNG image is invalid"):
            schema(**kwargs)


@pytest.mark.parametrize(("dimensions", "accepted"), [
    ((2048, 24), True), ((24, 2048), True), ((2049, 24), False),
    ((24, 2049), False), ((2001, 2000), False),
])
def test_logo_dimensions_are_checked_independently_of_compressed_size(dimensions, accepted):
    output = BytesIO()
    Image.new("1", dimensions, 1).save(output, format="PNG", optimize=True)
    assert output.tell() < 256_000
    data_url = "data:image/png;base64," + b64encode(output.getvalue()).decode()

    if accepted:
        assert StampCustomization(logo_png_data_url=data_url).logo_png_data_url
    else:
        with pytest.raises(ValidationError, match="PNG image is invalid"):
            StampCustomization(logo_png_data_url=data_url)


def test_image_decoder_limit_is_a_validation_error(monkeypatch):
    output = BytesIO()
    Image.new("RGBA", (16, 16), "white").save(output, format="PNG")
    data_url = "data:image/png;base64," + b64encode(output.getvalue()).decode()
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)

    with pytest.raises(ValidationError, match="PNG image is invalid"):
        StampCustomization(logo_png_data_url=data_url)


@pytest.mark.parametrize("has_ink", [True, False], ids=["visible-drawing", "empty-canvas"])
def test_drawn_signature_payload_requires_visible_pixels(has_ink):
    from core_api.modules.signature_request.workflow_schema import ClientEvidence, GeolocationEvidence, SignCommand

    ink = Image.new("RGBA", (16, 16))
    if has_ink:
        ink.paste((18, 26, 40, 255), (3, 3, 9, 5))
    output = BytesIO()
    ink.save(output, format="PNG")
    command = {
        "consent": True, "consent_version": "rubrica-evidence-v2",
        "client": ClientEvidence(), "geolocation": GeolocationEvidence(status="denied"),
        "drawn_signature_png_data_url": "data:image/png;base64," + b64encode(output.getvalue()).decode(),
    }

    if has_ink:
        assert SignCommand(**command).drawn_signature_png_data_url
    else:
        with pytest.raises(ValidationError, match="PNG image is invalid"):
            SignCommand(**command)
