import streamlit as st
import pandas as pd
import sqlite3
import os
import plotly.express as px
import requests
from datetime import datetime

# Configuração de caminhos
DB_PATH = os.path.join("data", "banco.db")

def init_db():
    if not os.path.exists("data"):
        os.makedirs("data")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS chamados (
            id INTEGER PRIMARY KEY,
            assunto TEXT,
            status TEXT,
            prioridade TEXT,
            data_criacao DATE,
            tecnico TEXT
        )
    ''')
    conn.commit()
    conn.close()

def sync_zendesk(subdomain, email, token):
    url = f"https://{subdomain}.zendesk.com/api/v2/tickets.json"
    auth = (f"{email}/token", token)
    
    try:
        response = requests.get(url, auth=auth)
        if response.status_code == 200:
            tickets = response.json().get('tickets', [])
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            
            for t in tickets:
                cursor.execute('''
                    INSERT OR REPLACE INTO chamados (id, assunto, status, prioridade, data_criacao, tecnico)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (t['id'], t['subject'], t['status'], t['priority'], t['created_at'][:10], "Zendesk API"))
            
            conn.commit()
            conn.close()
            return True, f"{len(tickets)} chamados sincronizados!"
        else:
            return False, f"Erro: {response.status_code} - {response.text}"
    except Exception as e:
        return False, str(e)

def get_data():
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query("SELECT * FROM chamados", conn)
    conn.close()
    return df

st.set_page_config(page_title="Dashboard Suporte Zendesk", layout="wide")

init_db()

# Sidebar - Configurações
st.sidebar.header("⚙️ Configuração Zendesk")
zd_subdomain = st.sidebar.text_input("Subdomínio (ex: neowrk)", help="Apenas o nome antes de .zendesk.com")
zd_email = st.sidebar.text_input("E-mail de Acesso")
zd_token = st.sidebar.text_input("API Token", type="password")

if st.sidebar.button("Sincronizar com Zendesk"):
    if zd_subdomain and zd_email and zd_token:
        with st.spinner("Buscando dados..."):
            success, msg = sync_zendesk(zd_subdomain, zd_email, zd_token)
            if success:
                st.sidebar.success(msg)
            else:
                st.sidebar.error(msg)
    else:
        st.sidebar.warning("Preencha todos os campos da API.")

df = get_data()

st.title("📊 Painel de Chamados - Suporte Neowrk")
st.markdown("---")

if not df.empty:
    # Métricas
    col1, col2, col3 = st.columns(3)
    col1.metric("Total de Chamados", len(df))
    col2.metric("Chamados Abertos", len(df[df['status'] == 'open']))
    col3.metric("Prioridade Alta/Urgente", len(df[df['prioridade'].isin(['high', 'urgent'])]))

    st.markdown("### Visualização de Dados")
    c1, c2 = st.columns(2)

    with c1:
        fig_status = px.pie(df, names='status', title='Distribuição por Status', hole=0.4)
        st.plotly_chart(fig_status, use_container_width=True)

    with c2:
        fig_date = px.line(df.groupby('data_criacao').size().reset_index(name='count'), 
                          x='data_criacao', y='count', title='Chamados criados por Dia')
        st.plotly_chart(fig_date, use_container_width=True)

    st.markdown("### Detalhes dos Chamados")
    st.dataframe(df, use_container_width=True)
else:
    st.info("Nenhum dado encontrado. Configure a API no menu lateral e clique em Sincronizar.")
