# Centralized configuration for AI Models

# Primary model used across the daily signal and interactive assistant
MODEL = "gemini-helium"

# Ordered fallback list if the primary model hits rate limits (429) or transient outages (5xx)
FALLBACK_MODELS = (
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-2.5-flash",
)
