import streamlit as st
import pandas as pd
import sqlite3
import os
import plotly.express as px
import requests
from datetime import datetime, timedelta
import ssl
import json
from requests.adapters import HTTPAdapter
from urllib3.poolmanager import PoolManager

# Classe para forçar TLS moderno
class TLSAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self.poolmanager = PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            ssl_version=ssl.PROTOCOL_TLSv1_2,
            **pool_kwargs
        )

# Configuração de caminhos absolutos
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "banco.db")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

def init_db():
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # Criar tabela sem o campo 'finalidade' e com os novos campos solicitados
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS chamados (
            id INTEGER PRIMARY KEY,
            assunto TEXT,
            status TEXT,
            prioridade TEXT,
            data_criacao DATE,
            organizacao TEXT,
            funcionalidade TEXT,
            time_neowrk TEXT,
            nivel TEXT,
            modulo TEXT,
            sla_status TEXT
        )
    ''')
    
    # MIGRACAO: Verifica colunas existentes e garante a estrutura correta
    cursor.execute("PRAGMA table_info(chamados)")
    columns = [info[1] for info in cursor.fetchall()]
    
    target_cols = ['organizacao', 'funcionalidade', 'time_neowrk', 'nivel', 'modulo', 'sla_status']
    for col in target_cols:
        if col not in columns:
            try: cursor.execute(f"ALTER TABLE chamados ADD COLUMN {col} TEXT")
            except: pass
            
    conn.commit()
    conn.close()


def save_config(subdomain, email, token):
    config_data = {
        "subdomain": subdomain, 
        "email": email, 
        "token": token,
        "last_sync": datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
        "last_sync_date": datetime.now().strftime('%Y-%m-%d')
    }
    with open(CONFIG_PATH, "w") as f:
        json.dump(config_data, f)

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                return json.load(f)
        except: return None
    return None

def sync_zendesk(subdomain, email, token):
    subdomain = subdomain.replace(".zendesk.com", "").strip()
    um_ano_atras = (datetime.now() - timedelta(days=365)).strftime('%Y-%m-%dT%H:%M:%SZ')
    auth = (f"{email}/token", token)
    session = requests.Session()
    session.mount('https://', TLSAdapter())
    
    org_map = {}
    field_map = {} # Mapeamento de IDs para campos customizados
    
    try:
        # 1. Busca Organizações
        org_url = f"https://{subdomain}.zendesk.com/api/v2/organizations.json"
        while org_url:
            r_org = session.get(org_url, auth=auth, timeout=30)
            if r_org.status_code == 200:
                o_data = r_org.json()
                for o in o_data.get('organizations', []):
                    org_map[o['id']] = o['name']
                org_url = o_data.get('next_page')
            else: break

        # 2. Busca Definições de Campos Customizados (Funcionalidade, Nível, Time, Módulo)
        f_url = f"https://{subdomain}.zendesk.com/api/v2/ticket_fields.json"
        r_fields = session.get(f_url, auth=auth, timeout=30)
        
        # Dicionário para armazenar opções de dropdowns se necessário
        field_options = {}

        if r_fields.status_code == 200:
            fields_data = r_fields.json().get('ticket_fields', [])
            
            for f in fields_data:
                title = str(f.get('title', '')).lower()
                f_id = f['id']
                
                # Mapeamento robusto baseado no diagnóstico real
                if 'funcionalidade' in title:
                    field_map['func_id'] = f_id
                
                # Foco no campo ID: 360049322391 (Nível) conforme diagnosticado
                if f_id == 360049322391 or title == 'nível' or title == 'nivel':
                    field_map['nivel_id'] = f_id
                    if f.get('custom_field_options'):
                        field_options[f_id] = {str(opt['value']): opt['name'] for opt in f['custom_field_options']}
                
                if 'time' in title and 'neowrk' in title:
                    field_map['time_id'] = f_id
                if 'módulo' in title or 'modulo' in title:
                    field_map['modulo_id'] = f_id
        
        print(f"DEBUG: Mapeamento de Campos: {field_map}")
        # print(f"DEBUG: Opções detectadas: {field_options}")

        # 3. Busca Todos os Tickets do último ano (incluindo métricas de SLA)
        # Removemos o filtro de custom_field de time para sincronizar todos os chamados e permitir análise geral de N3
        query = f"type:ticket created>{um_ano_atras}"
        url = f"https://{subdomain}.zendesk.com/api/v2/search.json?query={query}&sort_by=created_at&sort_order=desc&include=slas"
        
        all_tickets = []
        while url:
            response = session.get(url, auth=auth, timeout=30)
            if response.status_code == 200:
                data = response.json()
                all_tickets.extend(data.get('results', []))
                url = data.get('next_page')
            else: break
            
        if all_tickets:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            for t in all_tickets:
                org_id = t.get('organization_id')
                org_name = org_map.get(org_id, "Sem Organização")
                
                # Extração de Campos Customizados por ID
                func_val = "Não Definido"
                nivel_val = "Não Definido"
                time_val = "Não Definido"
                modulo_val = "Não Definido"
                
                for cf in t.get('custom_fields', []):
                    val_raw = cf.get('value')
                    val = str(val_raw) if val_raw is not None else ""
                    cf_id = cf['id']
                    
                    if cf_id == field_map.get('func_id'):
                        func_val = val if val else "Não Definido"
                    elif cf_id == field_map.get('nivel_id'):
                        # Tenta traduzir o valor da tag para o nome amigável usando field_options
                        friendly_val = val
                        if cf_id in field_options and val in field_options[cf_id]:
                            friendly_val = field_options[cf_id][val]
                        
                        v_up = str(friendly_val).upper().replace("_", " ").strip()
                        if 'N1' in v_up or v_up == '1' or 'NÍVEL 1' in v_up or 'NIVEL 1' in v_up or 'SUPORTE N1' in v_up or 'NIVEL_1' in v_up: nivel_val = 'N1'
                        elif 'N2' in v_up or v_up == '2' or 'NÍVEL 2' in v_up or 'NIVEL 2' in v_up or 'SUPORTE N2' in v_up or 'NIVEL_2' in v_up: nivel_val = 'N2'
                        elif 'N3' in v_up or v_up == '3' or 'NÍVEL 3' in v_up or 'NIVEL 3' in v_up or 'SUPORTE N3' in v_up or 'NIVEL_3' in v_up: nivel_val = 'N3'
                        elif 'ONBOARDING' in v_up: nivel_val = 'Onboarding'
                        else: nivel_val = friendly_val if friendly_val else "Não Definido"
                    elif cf_id == field_map.get('time_id'):
                        time_val = val if val else "Não Definido"
                    elif cf_id == field_map.get('modulo_id'):
                        modulo_val = val if val else "Não Definido"
                
                # Extração de Status de SLA interno do Zendesk
                # O campo breach_at indica QUANDO vai ocorrer a violação (pode ser no futuro).
                # Só considera violado se a data de breach já passou.
                sla_status = "Dentro do SLA"
                agora_utc = datetime.utcnow()
                if t.get('slas') and t['slas'].get('policy_metrics'):
                    for metric in t['slas']['policy_metrics']:
                        breach_at_str = metric.get('breach_at')
                        if breach_at_str:
                            try:
                                breach_dt = datetime.strptime(breach_at_str[:19], '%Y-%m-%dT%H:%M:%S')
                                if breach_dt < agora_utc:
                                    sla_status = "SLA Violado"
                                    break
                            except Exception:
                                pass

                cursor.execute('''
                    INSERT OR REPLACE INTO chamados (id, assunto, status, prioridade, data_criacao, organizacao, funcionalidade, time_neowrk, nivel, modulo, sla_status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (t['id'], t['subject'], t['status'], t['priority'], t['created_at'][:10], org_name, func_val, time_val, nivel_val, modulo_val, sla_status))
            conn.commit()
            conn.close()
            return True, len(all_tickets)
        return False, "Nenhum ticket encontrado."
    except Exception as e:
        return False, f"Erro Conexão: {str(e)}"

def load_data():
    if not os.path.exists(DB_PATH):
        return pd.DataFrame()
    conn = sqlite3.connect(DB_PATH)
    # Selecionamos apenas as colunas oficiais do novo escopo
    df = pd.read_sql_query("SELECT id, assunto, status, prioridade, data_criacao, organizacao, funcionalidade, time_neowrk, nivel, modulo, sla_status FROM chamados", conn)
    conn.close()
    if not df.empty:
        df['data_criacao'] = pd.to_datetime(df['data_criacao']).dt.normalize()
    return df

def get_weekly_ranges():
    hoje = datetime.now().date()
    dias_atras_para_sexta_atual = (hoje.weekday() - 4) % 7
    sexta_atual = hoje - timedelta(days=dias_atras_para_sexta_atual)
    quinta_atual = sexta_atual + timedelta(days=6)
    sexta_anterior = sexta_atual - timedelta(days=7)
    quinta_anterior = sexta_anterior + timedelta(days=6)
    return (sexta_atual, quinta_atual), (sexta_anterior, quinta_anterior)

st.set_page_config(page_title="Dashboard Suporte Neowrk", layout="wide")

# Estilização Neo.AI (Layout Externo)
st.markdown("""
    <style>
    /* Fundo Principal e Sidebar */
    [data-testid="stAppViewContainer"], [data-testid="stSidebar"] {
        background-color: #0E1117 !important;
    }
    
    /* Títulos e Textos Gerais */
    h1, h2, h3, p, span, label, .stMarkdown {
        color: #FFFFFF !important;
        font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
    }
    
    /* Estilização das Abas (Tabs) estilo Neo.AI */
    .stTabs [data-baseweb="tab-list"] {
        gap: 8px;
        background-color: transparent;
        padding: 10px 0px;
    }

    .stTabs [data-baseweb="tab"] {
        height: 45px;
        background-color: #1E1E1E;
        border-radius: 8px;
        color: #FFFFFF !important;
        padding: 0px 20px;
        border: 1px solid #333;
        transition: all 0.3s;
    }

    .stTabs [data-baseweb="tab"]:hover {
        border-color: #FFC107;
    }

    .stTabs [aria-selected="true"] {
        background-color: #FFC107 !important;
        color: #000000 !important;
        font-weight: bold !important;
        border-color: #FFC107 !important;
    }

    /* Esconder a linha padrão das abas */
    .stTabs [data-baseweb="tab-highlight"] {
        display: none !important;
    }
    
    /* Botões Customizados */
    div.stButton > button {
        background-color: #FFC107 !important;
        color: #000000 !important;
        border-radius: 8px !important;
        font-weight: bold !important;
        border: none !important;
        padding: 10px 24px !important;
    }

    /* Estilização da Engrenagem (Popover) */
    [data-testid="stPopover"] button {
        background-color: #1E1E1E !important;
        color: #FFFFFF !important;
        border: 1px solid #333 !important;
    }

    /* Cards de Métrica Customizados */
    .neo-card {
        background-color: #1E1E1E;
        padding: 1.5rem;
        border-radius: 12px;
        border-left: 4px solid #FFC107;
        margin: 10px 0px;
        box-shadow: 0 4px 6px rgba(0,0,0,0.3);
    }
    .neo-label { color: #AAAAAA; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 5px; }
    .neo-value { color: #FFC107; font-size: 1.8rem; font-weight: bold; }

    /* Ajuste da Sidebar */
    section[data-testid="stSidebar"] .stSelectbox label {
        color: #FFC107 !important;
        font-weight: bold;
    }
    </style>
    """, unsafe_allow_html=True)

def neo_metric(label, value):
    st.markdown(f"""
        <div class="neo-card">
            <div class="neo-label">{label}</div>
            <div class="neo-value">{value}</div>
        </div>
    """, unsafe_allow_html=True)

init_db()
config = load_config()

# Auto-Sync na abertura
if 'synced' not in st.session_state:
    if config and config.get('subdomain') and config.get('email') and config.get('token'):
        with st.status("🚀 Sincronizando dados...", expanded=False) as status:
            success, result = sync_zendesk(config['subdomain'], config['email'], config['token'])
            if success:
                save_config(config['subdomain'], config['email'], config['token'])
                status.update(label=f"✅ Atualizado: {result} chamados!", state="complete")
            else:
                status.update(label="❌ Falha na atualização", state="error")
    st.session_state.synced = True

# Cabeçalho
header_col1, header_col2, header_col3 = st.columns([3, 1, 1])
with header_col1:
    st.title("📊 Dashboard de Suporte - Neowrk")
with header_col2:
    config = load_config()
    if config and 'last_sync' in config:
        st.caption(f"🕒 Última Sincronização\n{config['last_sync']}")

with header_col3:
    with st.popover("⚙️ Configurações"):
        zd_subdomain = st.text_input("Subdomínio", value=config.get('subdomain', "") if config else "")
        zd_email = st.text_input("E-mail", value=config.get('email', "") if config else "")
        # Token nunca é pré-preenchido na tela — usuário deve redigitar para alterar
        token_salvo = config.get('token', "") if config else ""
        token_placeholder = "••••••••••••••••" if token_salvo else ""
        zd_token_novo = st.text_input("API Token (deixe em branco para manter o atual)", placeholder=token_placeholder, type="password")
        zd_token = zd_token_novo if zd_token_novo else token_salvo
        if st.button("🚀 Forçar Sincronização"):
            if zd_subdomain and zd_email and zd_token:
                with st.spinner("Sincronizando..."):
                    success, result = sync_zendesk(zd_subdomain, zd_email, zd_token)
                    if success:
                        save_config(zd_subdomain, zd_email, zd_token)
                        st.rerun()
            else: st.warning("Dados incompletos.")

st.markdown("---")
df_raw = load_data()

if not df_raw.empty:
    # Tratamento de Nulos e Padronização de Nível
    df_raw['organizacao'] = df_raw['organizacao'].fillna("Sem Organização").astype(str)
    df_raw['funcionalidade'] = df_raw['funcionalidade'].fillna("Não Definido").astype(str)
    df_raw['time_neowrk'] = df_raw['time_neowrk'].fillna("Não Definido").astype(str)
    df_raw['modulo'] = df_raw['modulo'].fillna("Não Definido").astype(str)
    df_raw['nivel'] = df_raw['nivel'].fillna("Não Definido").astype(str)
    
    # Garante padronização do Nível para todos os dados carregados
    def padronizar_nivel(row):
        val = str(row.get('nivel', '')).upper().replace("_", " ").strip()
        
        # TENTATIVA 1: Campo oficial do Zendesk tem prioridade
        if 'N1' in val or val == '1' or 'NÍVEL 1' in val or 'NIVEL 1' in val: return 'N1'
        if 'N2' in val or val == '2' or 'NÍVEL 2' in val or 'NIVEL 2' in val: return 'N2'
        if 'N3' in val or val == '3' or 'NÍVEL 3' in val or 'NIVEL 3' in val: return 'N3'
        if 'ONBOARDING' in val: return 'Onboarding'
        
        # TENTATIVA 2 (Fallback): Busca no Assunto APENAS se o campo oficial estiver vazio/indefinido
        assunto = str(row.get('assunto', '')).upper()
        if 'N3' in assunto or 'NIVEL 3' in assunto or 'NÍVEL 3' in assunto: return 'N3'
        if 'N2' in assunto or 'NIVEL 2' in assunto or 'NÍVEL 2' in assunto: return 'N2'
        if 'N1' in assunto or 'NIVEL 1' in assunto or 'NÍVEL 1' in assunto: return 'N1'
        if 'ONBOARDING' in assunto: return 'Onboarding'
        
        return 'Não Definido'
    
    df_raw['nivel'] = df_raw.apply(padronizar_nivel, axis=1)


    with st.sidebar:
        st.header("🔍 Filtros")
        (s_at_ini, s_at_fim), (s_ant_ini, s_ant_fim) = get_weekly_ranges()
        label_atual = f"Semana Atual ({s_at_ini.strftime('%d/%m')} - {s_at_fim.strftime('%d/%m')})"
        label_anterior = f"Semana Anterior ({s_ant_ini.strftime('%d/%m')} - {s_ant_fim.strftime('%d/%m')})"
        
        # Define a lista de opções e o índice padrão para "Semana Anterior"
        opcoes_periodo = [label_atual, label_anterior, "Geral", "Hoje", "Últimos 30 Dias", "Personalizado"]
        index_default = opcoes_periodo.index(label_anterior)
        
        periodo = st.selectbox("Escolher Período", opcoes_periodo, index=index_default)

    # Aplicação dos Filtros de Período
    df_f = df_raw.copy()
    
    # Filtro fixo por time_do_suporte e remoção da organização Neowrk
    df_f = df_f[
        (df_f['time_neowrk'] == 'time_do_suporte') & 
        (df_f['organizacao'].str.lower() != 'neowrk')
    ]
    
    hoje_ts = pd.Timestamp(datetime.now().date()).normalize()
    if periodo == label_atual:
        df_f = df_f[(df_f['data_criacao'].dt.date >= s_at_ini) & (df_f['data_criacao'].dt.date <= s_at_fim)]
    elif periodo == label_anterior:
        df_f = df_f[(df_f['data_criacao'].dt.date >= s_ant_ini) & (df_f['data_criacao'].dt.date <= s_ant_fim)]
    elif periodo == "Hoje":
        df_f = df_f[df_f['data_criacao'] == hoje_ts]
    elif periodo == "Últimos 30 Dias":
        df_f = df_f[df_f['data_criacao'] >= (hoje_ts - timedelta(days=30))]
    elif periodo == "Personalizado":
        dr = st.sidebar.date_input("Intervalo", [hoje_ts.date() - timedelta(days=7), hoje_ts.date()])
        if len(dr) == 2:
            df_f = df_f[(df_f['data_criacao'].dt.date >= dr[0]) & (df_f['data_criacao'].dt.date <= dr[1])]

    if df_f.empty:
        st.warning(f"⚠️ Sem dados para os filtros selecionados.")
    else:
        # Métricas de Topo (Estilo Neo.AI)
        m1, m2, m3, m4 = st.columns(4)
        with m1: neo_metric("Tickets no Período", len(df_f))
        with m2: neo_metric("Abertos (Backlog)", len(df_f[df_f['status'].isin(['open', 'new', 'pending', 'Aberto'])]))
        with m3: neo_metric("Fechados", len(df_f[df_f['status'].isin(['closed', 'solved', 'Fechado'])]))
        with m4: neo_metric("Críticos / Urgentes", len(df_f[df_f['prioridade'].isin(['high', 'urgent', 'Alta'])]))

        tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(["📈 Visão Geral", "📊 Histórico Total", "🧩 Funcionalidades", "🛑 N3 Pendentes", "⏱️ SLA", "🧠 Insights e Ações", "🔍 Saneamento"])
        
        with tab1:
            st.subheader("📈 Visão Geral de Performance")
            c1, c2 = st.columns(2)
            with c1: 
                st.plotly_chart(px.pie(df_f, names='status', title='Proporção por Status', hole=0.4, 
                                       color_discrete_sequence=px.colors.qualitative.Pastel), use_container_width=True)
            with c2:
                status_counts = df_f.groupby('status').size().reset_index(name='qtd')
                st.plotly_chart(px.bar(status_counts, x='status', y='qtd', title='Volume Bruto por Status', 
                                       color='status', text='qtd', color_discrete_sequence=px.colors.qualitative.Safe), use_container_width=True)
            
            # Gráfico de Volume Diário por Nível (Revalidado)
            st.markdown("---")
            # Agrupamento explícito garantindo que o nível seja considerado
            vol_diario_nivel = df_f.groupby(['data_criacao', 'nivel']).size().reset_index(name='qtd')
            
            # Forçar a coluna nivel como categórica para garantir a ordem e exibição na legenda
            niveis_ordem = ["N1", "N2", "N3", "Onboarding", "Não Definido"]
            vol_diario_nivel['nivel'] = pd.Categorical(vol_diario_nivel['nivel'], categories=niveis_ordem, ordered=True)
            vol_diario_nivel = vol_diario_nivel.sort_values(['data_criacao', 'nivel'])

            fig_diario = px.bar(vol_diario_nivel, 
                                x='data_criacao', 
                                y='qtd', 
                                color='nivel',
                                title="Volume de Chamados por Dia e Nível", 
                                text='qtd',
                                barmode='stack',
                                category_orders={"nivel": niveis_ordem},
                                color_discrete_map={
                                    "N1": "#00CC96", 
                                    "N2": "#636EFA", 
                                    "N3": "#EF553B", 
                                    "Onboarding": "#FFA15A",
                                    "Não Definido": "#7F7F7F"
                                })
            
            fig_diario.update_layout(
                xaxis_title="Data de Criação", 
                yaxis_title="Quantidade de Chamados",
                legend_title="Nível",
                hovermode="x unified"
            )
            st.plotly_chart(fig_diario, use_container_width=True)
        
        with tab2:
            st.subheader("📊 Histórico de Volume (Fila: time_do_suporte)")
            # Volume total histórico (sem filtro de período da sidebar, apenas o filtro de time e sem Neowrk)
            df_historico = df_raw[
                (df_raw['time_neowrk'] == 'time_do_suporte') & 
                (df_raw['organizacao'].str.lower() != 'neowrk')
            ].copy()
            if not df_historico.empty:
                # Extração de Anos e Semanas (Sexta a Quinta)
                df_historico['ano'] = df_historico['data_criacao'].dt.year
                # Ajuste para que a semana comece na sexta-feira (4 no Python weekday)
                # Subtraímos 4 dias da data para "alinhar" a sexta-feira ao início da semana para o agrupamento
                df_historico['data_alinhada_sexta'] = df_historico['data_criacao'] - pd.to_timedelta((df_historico['data_criacao'].dt.weekday - 4) % 7, unit='D')
                df_historico['semana_label_longo'] = df_historico['data_alinhada_sexta'].dt.strftime('%d/%m')
                
                anos_disponiveis = sorted(df_historico['ano'].unique(), reverse=True)
                
                # Métricas por Ano
                cols_ano = st.columns(len(anos_disponiveis))
                for i, ano in enumerate(anos_disponiveis):
                    qtd_ano = len(df_historico[df_historico['ano'] == ano])
                    cols_ano[i].metric(f"Tickets em {ano}", qtd_ano)
                
                st.markdown("---")
                
                # Gráfico de evolução semanal comparativo por Nível (Apenas últimos 3 meses)
                tres_meses_atras = pd.Timestamp(datetime.now() - timedelta(days=90))
                df_historico_recente = df_historico[df_historico['data_criacao'] >= tres_meses_atras].copy()
                
                if not df_historico_recente.empty:
                    # Usamos a data da sexta-feira como referência para o eixo X
                    vol_semanal_ano_nivel = df_historico_recente.groupby(['ano', 'data_alinhada_sexta', 'semana_label_longo', 'nivel']).size().reset_index(name='qtd')
                    st.plotly_chart(px.bar(vol_semanal_ano_nivel, x='semana_label_longo', y='qtd', color='nivel', facet_row='ano',
                                           title="Comparativo Semanal (Últimos 3 Meses) por Ano e Nível", text='qtd', barmode='stack'), use_container_width=True)
                else:
                    st.info("Sem dados suficientes para o comparativo semanal nos últimos 3 meses.")
                
                # Top Organizações nos últimos 6 meses da fila com Percentual
                seis_meses_atras = pd.Timestamp(datetime.now() - timedelta(days=180))
                df_top_recente = df_historico[df_historico['data_criacao'] >= seis_meses_atras].copy()
                
                if not df_top_recente.empty:
                    st.markdown("---")
                    st.subheader("🏆 Análise de Volume por Organização (Últimos 6 Meses)")
                    
                    # Cálculo de dados para os gráficos
                    top_orgs_full = df_top_recente.groupby('organizacao').size().reset_index(name='qtd').sort_values(by='qtd', ascending=False)
                    total_geral = top_orgs_full['qtd'].sum()
                    top_orgs_full['percentual'] = (top_orgs_full['qtd'] / total_geral * 100).round(1)
                    
                    # Pegamos o Top 10 para o gráfico de barras
                    top_10 = top_orgs_full.head(10).copy()
                    
                    col_top1, col_top2 = st.columns([3, 2])
                    
                    with col_top1:
                        # Gráfico de Barras com Valor e Percentual no Texto
                        fig_bars = px.bar(top_10, x='qtd', y='organizacao', orientation='h', 
                                           title="Top 10 Organizações (Volume Absoluto)", 
                                           color='qtd', 
                                           text=top_10.apply(lambda x: f"{x['qtd']} ({x['percentual']}%)", axis=1))
                        fig_bars.update_layout(yaxis={'categoryorder':'total ascending'})
                        st.plotly_chart(fig_bars, use_container_width=True)
                    
                    with col_top2:
                        # Gráfico de Rosca mostrando a representatividade das Top 10 vs Restante
                        top_10_sum = top_10['qtd'].sum()
                        outros_sum = total_geral - top_10_sum
                        
                        df_pie = top_10[['organizacao', 'qtd']].copy()
                        if outros_sum > 0:
                            df_pie = pd.concat([df_pie, pd.DataFrame([{'organizacao': 'Outras', 'qtd': outros_sum}])])
                        
                        fig_pie = px.pie(df_pie, values='qtd', names='organizacao', 
                                         title="Representatividade no Volume Total",
                                         hole=0.5,
                                         color_discrete_sequence=px.colors.qualitative.Pastel)
                        fig_pie.update_traces(textinfo='percent')
                        st.plotly_chart(fig_pie, use_container_width=True)
                else:
                    st.info("Sem dados suficientes para o Top 10 das organizações nos últimos 6 meses.")

                # Distribuição histórica completa por Organização e Nível (sem filtro de período)
                st.markdown("---")
                st.subheader("🏢 Distribuição Histórica por Organização e Nível (Todo o Período Disponível)")
                st.caption("⚠️ Esta seção exibe o histórico completo da fila, independente do filtro de período selecionado na sidebar.")
                
                if not df_historico.empty:
                    # Agrupamento para o Treemap usando df_historico (sem filtro de período)
                    org_nivel_data = df_historico.groupby(['organizacao', 'nivel']).size().reset_index(name='qtd')
                    
                    col_view1, col_view2 = st.columns([2, 1])
                    
                    with col_view1:
                        st.plotly_chart(px.treemap(org_nivel_data, 
                                                 path=[px.Constant("Todas as Organizações"), 'organizacao', 'nivel'], 
                                                 values='qtd',
                                                 color='nivel',
                                                 title="Visão Proporcional por Organização (Histórico Completo)",
                                                 color_discrete_sequence=px.colors.qualitative.Safe), use_container_width=True)
                    
                    with col_view2:
                        ranking_org = df_historico.groupby('organizacao').size().reset_index(name='Total').sort_values('Total', ascending=False).head(10)
                        st.write("**Top 10 Organizações (Histórico Completo):**")
                        st.dataframe(ranking_org, hide_index=True, use_container_width=True)
                else:
                    st.info("Nenhum dado histórico encontrado para esta fila.")
            else:
                st.info("Nenhum dado histórico encontrado para esta fila.")

        with tab3:
            st.subheader("🧩 Análise de Funcionalidades e Módulos")
            # Ajustado para considerar TODOS os chamados do período, não apenas os abertos
            df_func_analise = df_f.copy()
            
            if not df_func_analise.empty:
                col_f1, col_f2 = st.columns(2)
                
                with col_f1:
                    # Ranking de Funcionalidades com mais chamados (Total do período) e separação por módulo - Ordenado Crescente
                    func_modulo_counts = df_func_analise.groupby(['funcionalidade', 'modulo']).size().reset_index(name='qtd').sort_values(by='qtd', ascending=True)
                    st.plotly_chart(px.bar(func_modulo_counts, x='qtd', y='funcionalidade', orientation='h', 
                                           title="Total de Chamados por Funcionalidade e Módulo", 
                                           color='modulo', text='qtd', barmode='stack',
                                           color_discrete_sequence=px.colors.qualitative.Safe), use_container_width=True)
                
                with col_f2:
                    # Distribuição por Módulo e Funcionalidade (Total do período)
                    modulo_func = df_func_analise.groupby(['modulo', 'funcionalidade']).size().reset_index(name='qtd')
                    st.plotly_chart(px.sunburst(modulo_func, path=['modulo', 'funcionalidade'], values='qtd',
                                               title="Distribuição Total: Módulo > Funcionalidade"), use_container_width=True)
            else:
                st.info("✅ Não existem chamados para os filtros selecionados.")

        with tab4:
            st.subheader("🛑 Análise de Chamados N3 Pendentes")
            
            # --- SEÇÃO 1: N3 DA FILTRADA (Suporte + Período + Backlog Aberto) ---
            st.markdown("### 1. N3 - Filtro Atual (Suporte)")
            
            # Filtro A: Chamados N3 que estão Abertos (Independente do Período)
            # Filtro B: Chamados N3 Criados no Período (Mesmo se já estiverem encerrados)
            # Ambos restritos ao Time Suporte e sem Neowrk
            
            df_n3_base = df_raw[
                (df_raw['time_neowrk'] == 'time_do_suporte') & 
                (df_raw['organizacao'].str.lower() != 'neowrk') &
                (df_raw['nivel'] == 'N3')
            ].copy()

            # Lógica para pegar os abertos (backlog independente de data)
            df_n3_abertos_suporte = df_n3_base[df_n3_base['status'].isin(['open', 'new', 'pending', 'Aberto'])].copy()
            
            # Lógica para pegar os do período filtrado (inclusive os fechados)
            df_n3_periodo = df_f[df_f['nivel'] == 'N3'].copy()

            # União (Abertos agora + Criados no período) - Sem duplicatas
            df_n3_final = pd.concat([df_n3_abertos_suporte, df_n3_periodo]).drop_duplicates(subset='id')
            
            if not df_n3_final.empty:
                st.metric("Total N3 em Foco", len(df_n3_final))
                st.write(f"Exibindo N3 abertos no momento + chamados N3 criados no período: **{periodo}**.")
                st.dataframe(df_n3_final[['id', 'data_criacao', 'organizacao', 'assunto', 'prioridade', 'modulo', 'funcionalidade', 'status']].sort_values(by='data_criacao', ascending=False), use_container_width=True)
            else:
                st.info("Nenhum chamado N3 (aberto ou criado no período) encontrado para o suporte.")


            # --- SEÇÃO 2: N3 GERAL (Clientes - Ignora período e fila) ---
            st.markdown("---")
            st.markdown("### 2. N3 - Backlog Geral (Clientes)")
            df_n3_geral = df_raw[
                (df_raw['status'].isin(['open', 'new', 'pending', 'Aberto'])) & 
                (df_raw['nivel'].str.upper().str.contains('N3')) &
                (df_raw['organizacao'].str.lower() != 'neowrk')
            ].copy()
            
            if not df_n3_geral.empty:
                col_n3_1, col_n3_2 = st.columns([1, 2])
                with col_n3_1:
                    st.metric("Total N3 Geral", len(df_n3_geral))
                    prio_n3 = df_n3_geral.groupby('prioridade').size().reset_index(name='qtd')
                    st.plotly_chart(px.pie(prio_n3, values='qtd', names='prioridade', title="Prioridade N3 Geral", 
                                           hole=0.4, color_discrete_sequence=px.colors.sequential.Reds_r), use_container_width=True)
                with col_n3_2:
                    df_n3_geral['dias_aberto'] = (datetime.now() - df_n3_geral['data_criacao']).dt.days
                    st.plotly_chart(px.bar(df_n3_geral.sort_values('dias_aberto', ascending=False).head(10), 
                                           x='dias_aberto', y='organizacao', orientation='h',
                                           title="Top 10 N3 Geral Mais Antigos",
                                           color='dias_aberto', text='dias_aberto',
                                           hover_data=['assunto', 'time_neowrk']), use_container_width=True)
                st.dataframe(df_n3_geral[['id', 'data_criacao', 'time_neowrk', 'organizacao', 'assunto', 'prioridade', 'modulo', 'status']].sort_values('data_criacao'), use_container_width=True)
            else:
                st.success("🎉 Nenhum N3 pendente para clientes no backlog geral.")

            # --- SEÇÃO 3: BACKLOG NEOWRK (Interno - Apenas N3) ---
            st.markdown("---")
            st.markdown("### 3. Backlog Interno N3 - Organização Neowrk")
            
            # Filtro de chamados abertos da Neowrk nível N3
            df_neowrk_geral = df_raw[
                (df_raw['status'].isin(['open', 'new', 'pending', 'Aberto'])) & 
                (df_raw['organizacao'].str.lower() == 'neowrk') &
                (df_raw['nivel'].str.upper().str.contains('N3'))
            ].copy()
            
            if not df_neowrk_geral.empty:
                col_neo1, col_neo2 = st.columns([1, 2])
                with col_neo1:
                    st.metric("N3 Pendentes Neowrk", len(df_neowrk_geral))
                    
                    prio_neo = df_neowrk_geral.groupby('prioridade').size().reset_index(name='qtd')
                    st.plotly_chart(px.pie(prio_neo, values='qtd', names='prioridade', title="Prioridade (N3 Neowrk)", 
                                           hole=0.4, color_discrete_sequence=px.colors.sequential.Reds_r), use_container_width=True)
                with col_neo2:
                    time_neo = df_neowrk_geral.groupby('time_neowrk').size().reset_index(name='qtd')
                    st.plotly_chart(px.bar(time_neo, x='qtd', y='time_neowrk', orientation='h',
                                           title="N3 Neowrk por Fila",
                                           color='time_neowrk', text='qtd'), use_container_width=True)
                
                st.write("**Lista de Chamados N3 Neowrk:**")
                st.dataframe(df_neowrk_geral[['id', 'data_criacao', 'time_neowrk', 'assunto', 'prioridade', 'modulo', 'status']].sort_values('data_criacao'), use_container_width=True)
            # AJUSTADO: Chamados Abertos especificamente da organização Neowrk para o time_do_suporte
            st.markdown("---")
            st.subheader("🏢 Chamados Abertos: Neowrk (Fila Suporte)")
            
            # Filtro: Abertos E Organização Neowrk E Time Suporte
            df_neowrk_suporte = df_raw[
                (df_raw['status'].isin(['open', 'new', 'pending', 'Aberto'])) & 
                (df_raw['organizacao'].str.lower() == 'neowrk') &
                (df_raw['time_neowrk'] == 'time_do_suporte')
            ].copy()
            
            if not df_neowrk_suporte.empty:
                col_neo1, col_neo2 = st.columns([1, 2])
                with col_neo1:
                    st.metric("Pendente Neowrk (Suporte)", len(df_neowrk_suporte))
                    # Distribuição por Nível
                    nivel_neo = df_neowrk_suporte.groupby('nivel').size().reset_index(name='qtd')
                    st.plotly_chart(px.pie(nivel_neo, values='qtd', names='nivel', title="Nível (Neowrk no Suporte)", 
                                           hole=0.4, color_discrete_sequence=px.colors.qualitative.Pastel), use_container_width=True)
                    
                    # DEBUG INTEGRADO: Mostra valores brutos se houver Não Definido
                    if 'Não Definido' in df_neowrk_suporte['nivel'].values:
                        st.warning("Existem níveis 'Não Definido'. Verifique o banco de dados.")
                        if st.checkbox("Ver IDs dos tickets sem nível"):
                            st.write(df_neowrk_suporte[df_neowrk_suporte['nivel'] == 'Não Definido'][['id', 'assunto']])

                with col_neo2:
                    # Distribuição por Prioridade
                    prio_neo = df_neowrk_suporte.groupby('prioridade').size().reset_index(name='qtd')
                    st.plotly_chart(px.bar(prio_neo, x='qtd', y='prioridade', orientation='h',
                                           title="Prioridade (Neowrk no Suporte)",
                                           color='prioridade', text='qtd'), use_container_width=True)
                
                st.write("**Tabela de Chamados Neowrk no time_do_suporte:**")
                st.dataframe(df_neowrk_suporte[['id', 'data_criacao', 'assunto', 'prioridade', 'nivel', 'modulo', 'funcionalidade', 'status']].sort_values('data_criacao'), use_container_width=True)
            else:
                st.success("✅ A fila time_do_suporte não possui chamados da Neowrk abertos.")

        with tab5:
            st.subheader("⏱️ Análise de SLA (Dados Zendesk)")
            # Utilizamos agora a informação real de SLA vinda da API
            df_sla = df_f.copy()
            if not df_sla.empty:
                # Preenche valores vazios de sla_status caso existam
                df_sla['situacao_sla'] = df_sla['sla_status'].fillna("Dentro do SLA")
                
                sla_counts = df_sla.groupby('situacao_sla').size().reset_index(name='qtd')
                col_s1, col_s2 = st.columns(2)
                
                with col_s1:
                    st.plotly_chart(px.pie(sla_counts, names='situacao_sla', values='qtd', title="Situação Geral de SLA (Período)",
                                           color='situacao_sla', color_discrete_map={"Dentro do SLA": "#00CC96", "SLA Violado": "#EF553B"}), use_container_width=True)
                
                with col_s2:
                    # SLA por nível
                    sla_nivel = df_sla.groupby(['nivel', 'situacao_sla']).size().reset_index(name='qtd')
                    st.plotly_chart(px.bar(sla_nivel, x='nivel', y='qtd', color='situacao_sla', title="SLA por Nível",
                                           barmode='group', color_discrete_map={"Dentro do SLA": "#00CC96", "SLA Violado": "#EF553B"}), use_container_width=True)
                
                # Detalhamento de Chamados com SLA Violado
                st.markdown("---")
                df_violados = df_sla[df_sla['situacao_sla'] == "SLA Violado"].copy()
                
                if not df_violados.empty:
                    st.subheader(f"🚩 Detalhamento de Chamados com SLA Violado ({len(df_violados)})")
                    st.write("A tabela abaixo apresenta os chamados identificados pelo Zendesk como fora do SLA.")
                    st.dataframe(df_violados[['id', 'data_criacao', 'prioridade', 'organizacao', 'modulo', 'funcionalidade', 'assunto', 'status']].sort_values(by='data_criacao', ascending=False), use_container_width=True)
                else:
                    st.success("✅ Parabéns! Nenhum chamado violou o SLA no período selecionado.")
            else:
                st.info("Sem dados para análise de SLA.")

        with tab6:
            st.subheader("📋 Análise Estratégica e Dados")
            
            # Análise Estratégica (Métricas e Insights)
            n1_count = len(df_f[df_f['prioridade'].isin(['low', 'normal', 'Baixa', 'Média'])])
            n1_perc = (n1_count / len(df_f) * 100) if len(df_f) > 0 else 0
            
            col_in1, col_in2 = st.columns(2)
            with col_in1:
                st.info(f"**Volume N1 Estimado:** {n1_count} chamados ({n1_perc:.1f}%)")
                st.markdown("*   **Ação:** Criar base de conhecimento para temas recorrentes.")
            with col_in2:
                st.warning(f"**Críticos:** {len(df_f[df_f['prioridade'].isin(['urgent', 'high', 'Alta', 'Urgente'])])}")
                st.markdown("*   **Ação:** Priorizar resoluções de N3 e SLAs críticos.")
            
            st.markdown("---")
            st.write("**Base de Dados Detalhada (Período Selecionado):**")
            # Tabela integrada aqui
            st.dataframe(df_f[['id', 'data_criacao', 'organizacao', 'assunto', 'status', 'prioridade', 'modulo', 'funcionalidade', 'nivel']].sort_values(by='data_criacao', ascending=False), use_container_width=True)

        with tab7:
            st.subheader("🔍 Saneamento de Dados e Backlog Antigo")
            
            # 1. Identificação de Dados Incompletos (Baseado nos tratamentos de nulos do load_data)
            # Procuramos por valores que foram preenchidos como "Sem Organização", "Não Definido", etc.
            df_incompleto = df_f[
                (df_f['organizacao'] == "Sem Organização") | 
                (df_f['funcionalidade'] == "Não Definido") | 
                (df_f['time_neowrk'] == "Não Definido")
            ].copy()
            
            # 2. Chamados abertos com mais de 30 dias
            hoje = datetime.now()
            limite_30_dias = hoje - timedelta(days=30)
            df_antigos = df_f[
                (df_f['status'].isin(['open', 'new', 'pending', 'Aberto'])) & 
                (df_f['data_criacao'] < limite_30_dias)
            ].copy()
            
            col_san1, col_incompleto = st.columns(2)
            
            with col_san1:
                st.error(f"🚨 Chamados Abertos > 30 Dias: {len(df_antigos)}")
                if not df_antigos.empty:
                    st.dataframe(df_antigos[['id', 'data_criacao', 'organizacao', 'assunto', 'status']], use_container_width=True)
                else:
                    st.success("Nenhum chamado aberto há mais de 30 dias.")
            
            with col_incompleto:
                st.warning(f"⚠️ Chamados com Dados Incompletos: {len(df_incompleto)}")
                if not df_incompleto.empty:
                    # Mostrar quais campos estão faltando
                    st.write("Verifique os campos: Organização, Funcionalidade ou Time.")
                    st.dataframe(df_incompleto[['id', 'organizacao', 'funcionalidade', 'time_neowrk', 'assunto']], use_container_width=True)
                else:
                    st.success("Todos os chamados possuem os dados cadastrais básicos.")
else:
    st.info("👋 Bem-vindo! Configure a API no menu lateral.")
st.markdown("---")
st.caption("Neowrk Software Engineering - Gestão de Suporte")
