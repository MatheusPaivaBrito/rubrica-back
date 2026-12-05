"""Format checks for official identifiers. Verification of ownership is separate."""

import re


COMPANY_DOCUMENT_TYPES = {
    "BR": "BR_CNPJ",
    "US": "US_EIN",
    "PT": "PT_NIPC",
    "ES": "ES_NIF_ENTITY",
    "JP": "JP_CORPORATE_NUMBER",
}

PERSONAL_DOCUMENT_COUNTRIES = {
    "BR_CPF": "BR", "BR_CNPJ": "BR", "PT_NIF": "PT", "JP_MY_NUMBER": "JP",
    "ES_DNI": "ES", "ES_NIE": "ES",
}


PERSONAL_DOCUMENT_TYPES = {
    "BR": {"BR_CPF", "PASSPORT"},
    "US": {"PASSPORT"},
    "PT": {"PT_NIF", "PASSPORT"},
    "ES": {"ES_DNI", "ES_NIE", "PASSPORT"},
    "JP": {"PASSPORT", "RESIDENCE_CARD"},
}


def compact_identifier(value: str) -> str:
    return re.sub(r"[./\-\s]", "", value.strip().upper())


def normalize_brazilian_cnpj(value: str) -> str:
    result = compact_identifier(value)
    if not re.fullmatch(r"[A-Z0-9]{12}[0-9]{2}", result) or len(set(result)) == 1:
        raise ValueError("Invalid Brazilian CNPJ")
    for size, weights in (
        (12, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)),
        (13, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)),
    ):
        total = sum((ord(character) - 48) * weight for character, weight in zip(result[:size], weights, strict=True))
        remainder = total % 11
        if int(result[size]) != (0 if remainder < 2 else 11 - remainder):
            raise ValueError("Invalid Brazilian CNPJ")
    return result


def valid_portuguese_tax_number(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{9}", value) or len(set(value)) == 1:
        return False
    check = 11 - sum(int(digit) * weight for digit, weight in zip(value[:8], range(9, 1, -1), strict=True)) % 11
    return int(value[-1]) == (0 if check >= 10 else check)


def valid_spanish_personal_number(kind: str, value: str) -> bool:
    if kind == "ES_DNI":
        if not re.fullmatch(r"[0-9]{8}[A-Z]", value):
            return False
        number = value[:8]
    else:
        if not re.fullmatch(r"[XYZ][0-9]{7}[A-Z]", value):
            return False
        number = str("XYZ".index(value[0])) + value[1:8]
    return value[-1] == "TRWAGMYFPDXBNJZSQVHLCKE"[int(number) % 23]


def _valid_spanish_entity_number(value: str) -> bool:
    if not re.fullmatch(r"[ABCDEFGHJNPQRSUVW][0-9]{7}[0-9A-J]", value):
        return False
    total = 0
    for index, digit in enumerate(value[1:8]):
        part = int(digit) * (2 if index % 2 == 0 else 1)
        total += part // 10 + part % 10
    control = (-total) % 10
    if value[0] in "ABEH":
        return value[-1] == str(control)
    if value[0] in "NPQRSW":
        return value[-1] == "JABCDEFGHI"[control]
    return value[-1] in {str(control), "JABCDEFGHI"[control]}


def normalize_company_document(country: str, value: str) -> str:
    if country == "BR":
        return normalize_brazilian_cnpj(value)
    result = compact_identifier(value)
    if country == "US" and re.fullmatch(r"[0-9]{9}", result) and result != "000000000":
        return result
    if country == "PT" and valid_portuguese_tax_number(result):
        return result
    if country == "ES" and _valid_spanish_entity_number(result):
        return result
    if country == "JP" and re.fullmatch(r"[0-9]{13}", result):
        total = sum(int(digit) * (1 if index % 2 == 0 else 2) for index, digit in enumerate(reversed(result[1:])))
        if result[0] == str(9 - total % 9):
            return result
    raise ValueError("Invalid company identifier for the selected country")
