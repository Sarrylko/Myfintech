"""The app's transaction category labels ("Group > Item").

Keep in sync with TAXONOMY in frontend/src/app/(app)/transactions/page.tsx. Transactions store the
label in Transaction.plaid_category, which is what reports, budgets and the tax projection read.
"""

TAXONOMY: dict[str, list[str]] = {
    "Housing": ["Mortgage / Rent", "Property Tax", "HOA Fees", "Home Insurance", "Maintenance & Repairs",
                "Furnishings", "Cleaning Services", "Lawn / Snow Care", "Security Systems"],
    "Utilities": ["Electricity", "Water & Sewer", "Gas Utility", "Trash / Recycling", "Internet",
                  "Cable / Streaming TV", "Mobile Phone"],
    "Food & Dining": ["Groceries", "Restaurants", "Coffee Shops", "Fast Food", "Food Delivery", "Alcohol & Bars"],
    "Transportation": ["Fuel", "Parking", "Tolls", "Public Transit", "Rideshare (Uber/Lyft)", "Car Payment",
                       "Car Insurance", "Vehicle Maintenance", "DMV / Registration"],
    "Health & Medical": ["Doctor Visits", "Dental", "Vision", "Pharmacy", "Health Insurance",
                         "Therapy / Mental Health", "Medical Equipment", "Fitness / Gym"],
    "Shopping": ["General Merchandise", "Clothing", "Electronics", "Home Improvement", "Gifts",
                 "Personal Care Products", "Kids Items"],
    "Education": ["Tuition", "School Supplies", "Courses / Training", "Books", "Kids Activities",
                  "College Savings (529)"],
    "Kids & Family": ["Childcare / Daycare", "Allowance", "Activities / Sports", "Camps", "Babysitting"],
    "Income": ["Salary", "Bonus", "Interest Income", "Dividends", "Rental Income", "Side Hustle", "Refunds",
               "Transfers In"],
    "Savings & Investments": ["Brokerage Contributions", "Retirement Contributions (401k / IRA)",
                              "529 Contributions", "Emergency Fund", "Transfers Out"],
    "Financial": ["Bank Fees", "Loan Payments", "Credit Card Payments", "Interest Paid", "Tax Payments",
                  "Tax Refund"],
    "Travel": ["Flights", "Hotels", "Vacation Rentals", "Car Rental", "Travel Insurance", "Attractions",
               "Travel Dining"],
    "Entertainment": ["Movies", "Events / Concerts", "Streaming Services", "Gaming", "Hobbies", "Subscriptions"],
    "Personal Care": ["Salon / Spa", "Haircuts", "Cosmetics", "Massage", "Wellness"],
    "Insurance": ["Life Insurance", "Disability Insurance", "Umbrella Insurance"],
    "Business / Work": ["Business Expenses", "Professional Fees", "Software", "Office Supplies", "Travel (Work)"],
    "Taxes": ["Federal Tax", "State Tax", "Local Tax", "Estimated Payments"],
    "Transfers": ["Internal Transfer", "Credit Card Payment", "Account Transfer", "Wire Transfer", "Loan Payment"],
    "Miscellaneous": ["Cash Withdrawal", "Uncategorized", "Adjustment"],
}

UNCATEGORIZED = {"uncategorized", "miscellaneous > uncategorized", "miscellaneous", ""}


def all_labels(extra: list[str] | None = None) -> list[str]:
    labels = [f"{g} > {s}" for g, subs in TAXONOMY.items() for s in subs if s != "Uncategorized"]
    return labels + [x for x in (extra or []) if x and x not in labels]


def label_for(name: str, parent: str | None = None) -> str:
    """A custom category's label: "Parent > Name", or the taxonomy entry with that name, or the name."""
    if parent:
        return f"{parent} > {name}"
    for group, subs in TAXONOMY.items():
        if name in subs:
            return f"{group} > {name}"
    return name


def is_uncategorized(label: str | None) -> bool:
    return (label or "").strip().lower() in UNCATEGORIZED
