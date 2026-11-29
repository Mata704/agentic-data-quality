"""Shared visual styling for the Streamlit workspace."""

import streamlit as st


def apply_theme() -> None:
    st.markdown(
        """<style>
        .block-container { max-width: 1600px; padding-top: 1.8rem; }
        h1, h2, h3 { letter-spacing: -0.035em; }
        [data-testid="stSidebar"] {
            border-right: 1px solid color-mix(in srgb, currentColor 10%, transparent);
        }
        [data-testid="stSidebar"] [role="radiogroup"] label {
            border-radius: 10px; padding: .35rem .55rem;
        }
        [data-testid="stSidebar"] [role="radiogroup"] label:hover {
            background: color-mix(in srgb, #0d9488 10%, transparent);
        }
        [data-testid="stMetric"] {
            border: 1px solid color-mix(in srgb, currentColor 10%, transparent);
            border-radius: 14px; padding: 12px 14px;
            background: color-mix(in srgb, var(--secondary-background-color) 70%, transparent);
        }
        [data-testid="stMetricValue"] {
            font-variant-numeric: tabular-nums; font-size: 1.45rem; line-height: 1.3;
        }
        [data-testid="stMetricLabel"] p { font-size: .8rem; }
        [data-baseweb="tab-list"] { gap: .5rem; border-bottom: 1px solid #8794a733; }
        [data-baseweb="tab"] { padding: .75rem .8rem; font-weight: 600; }
        div[data-testid="stExpander"], div[data-testid="stVerticalBlockBorderWrapper"] {
            border-radius: 14px;
        }
        .studio-label { color: #0d9488; font-weight: 800; font-size: .75rem;
                        letter-spacing: .18em; text-transform: uppercase; }
        .studio-monitor {
            border: 1px solid color-mix(in srgb, #0d9488 30%, transparent);
            background: color-mix(in srgb, #0d9488 6%, var(--background-color));
            border-radius: 16px; padding: 1rem 1.1rem; margin: .25rem 0 1rem;
        }
        .studio-kicker { color: #0d9488; font-size: .72rem; font-weight: 800;
                         letter-spacing: .12em; text-transform: uppercase; }
        .studio-status { font-weight: 750; font-size: 1.1rem; margin-top: .2rem; }
        .studio-detail { opacity: .8; font-size: .84rem; margin-top: .2rem; }
        .studio-node { flex: 1 1 150px; min-width: 140px; max-width: 240px; }
        @media (max-width: 1200px) {
            .block-container { padding-left: 1rem; padding-right: 1rem; }
        }
        @media (max-width: 700px) { .block-container { padding-top: 1rem; } }
        </style>""",
        unsafe_allow_html=True,
    )
