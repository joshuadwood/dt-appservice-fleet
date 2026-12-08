"""Streamlit app. Streamlit runs its own Tornado server (no WSGI/ASGI entrypoint),
so this tests whether OneAgent picks it up via Tornado support."""
import os, time
import streamlit as st

VARIANT = os.getenv("APP_VARIANT", "streamlit")
st.set_page_config(page_title=f"CRUD ({VARIANT})")
st.title(f"CRUD ({VARIANT})")

if "db" not in st.session_state:
    st.session_state.db, st.session_state.next = {}, 1

name = st.text_input("name", "item")
qty = st.number_input("qty", 0, 1000, 1)
if st.button("create"):
    i = st.session_state.next; st.session_state.next += 1
    st.session_state.db[i] = {"id": i, "name": name, "qty": int(qty)}
if st.button("slow op"):
    time.sleep(0.25); st.write("slept 0.25s")
st.write({"service": VARIANT, "runtime": "python", "items": len(st.session_state.db)})
st.json(list(st.session_state.db.values()))
