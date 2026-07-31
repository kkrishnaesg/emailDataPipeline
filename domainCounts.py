import pandas as pd

df = pd.read_csv("Data/labeledEmails.csv")

domains = df["sender"].str.split("@").str[-1]

domain_counts = domains.value_counts()

TOP_N = 10
top_counts = domain_counts.iloc[:TOP_N]
others_count = domain_counts.iloc[TOP_N:].sum()
result = pd.concat([top_counts, pd.Series({"Others": others_count})])

print("Domain counts:")
print(result)
