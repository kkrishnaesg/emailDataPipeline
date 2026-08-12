"""Entry point for the email data pipeline."""

from emailExtractor import main as extract_emails
from emailTransformation import transform_records
from emailLoader import load_to_csv
import json
import os


def main():
    records = extract_emails()
    transformed = transform_records(records)
    output_path = os.path.join(os.path.dirname(__file__), "Data", "email_data_transformed.json")
    with open(output_path, "w", encoding="utf-8") as file:
        json.dump(transformed, file, indent=2, ensure_ascii=False)
    print(f"Transformed {len(transformed)} email record(s) to {output_path}")
    load_to_csv(transformed)
    return transformed


if __name__ == "__main__":
    main()
