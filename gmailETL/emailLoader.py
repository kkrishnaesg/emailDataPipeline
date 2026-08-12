"""Load transformed email records into a CSV file."""

import csv
import json
import os


def _csv_value(value):
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else value


def load_to_csv(records, output_path=None):
    output_path = output_path or os.path.join(os.path.dirname(__file__), "Data", "emailData.csv")
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    fields = sorted({key for record in records for key in record})
    with open(output_path, "w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({key: _csv_value(value) for key, value in record.items()} for record in records)
    return output_path


def main(input_path=None, output_path=None):
    input_path = input_path or os.path.join(os.path.dirname(__file__), "Data", "email_data_transformed.json")
    with open(input_path, encoding="utf-8") as file:
        records = json.load(file)
    path = load_to_csv(records, output_path)
    print(f"Loaded {len(records)} email record(s) into {path}")
    return path


if __name__ == "__main__":
    main()
