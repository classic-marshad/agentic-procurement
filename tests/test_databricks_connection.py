if __name__ == '__main__':
    from app.databricks.client import test_connection, test_overbilling_table_access
    from app.databricks.client import get_overbilling_cases

    print("Testing Databricks connection...")
    print(test_connection())

    print("\nTesting overbilling table access...")
    result = test_overbilling_table_access()

    if result["success"]:
        print("Overbilling table access successful!")
        print("Sample row:", result["sample_row"])

    print("\nFetching overbilling cases...")

    cases = get_overbilling_cases.invoke(dict(limit=5))

    print(f"Total cases returned: {len(cases)}")

    for case in cases:
        print(case)

    print("\nTesting LangChain tool registration...")

    print("Tool name:", get_overbilling_cases.name)
    print("Tool description:", get_overbilling_cases.description)
    print("Tool input schema:", get_overbilling_cases.args_schema.model_json_schema())
