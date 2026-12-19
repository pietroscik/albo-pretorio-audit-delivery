import subprocess
import sys
import asyncio

if sys.platform == "win32" and sys.version_info >= (3, 8):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from pathlib import Path
import click
import os
import re
import shlex

def sanitize_command_args(args):
    """Sanitizes command-line arguments to prevent command injection."""
    sanitized = []
    for arg in args:
        # Remove potentially dangerous characters
        safe_arg = re.sub(r'[;&|`$()\\]', '', arg)
        # Strip whitespace and quote characters
        safe_arg = safe_arg.strip().replace('"', '').replace("'", "")
        if safe_arg:
            sanitized.append(safe_arg)
    return sanitized

def run_subprocess_securely(cmd, env=None, cwd=None):
    """Runs a subprocess securely with sanitized command and environment."""
    try:
        # Log the command for debugging/audit
        print(f"Executing command: {' '.join(shlex.quote(part) for part in cmd)}")
        
        # Execute securely
        result = subprocess.run(
            cmd,
            check=True,
            env=env,
            cwd=cwd,
            shell=False  # Prevent shell injection
        )
        return result.returncode
    except subprocess.CalledProcessError as e:
        print(f"❌ Error executing command securely: {e}")
        return e.returncode


def safe_import(module_name, attr_name=None):
    """Safely import a module or attribute, returning None if not available."""
    try:
        module = __import__(module_name, fromlist=[attr_name] if attr_name else [])
        if attr_name:
            return getattr(module, attr_name, None)
        return module
    except ImportError:
        return None


# Try to import optional dependencies
ConfigManager = safe_import('delibere_comunali.core.config_manager', 'ConfigManager')
EnterpriseOrchestrator = safe_import('delibere_comunali.core.enterprise_orchestration', 'EnterpriseOrchestrator')
get_privacy_guard = safe_import('delibere_comunali.utils.privacy_guard', 'get_privacy_guard')


@click.group()
def cli():
    """Strumento CLI per l'analisi e l'audit degli albo pretori comunali."""
    pass


@cli.command()
@click.argument('ente_arg', metavar='[ENTE]', required=False, default=None)
@click.option('--ente', 'ente_opt', type=str, default=None, help='Identificativo ente (alternativa all\'argomento posizionale)')
@click.option('-w', '--workflow', type=click.Choice(['full', 'analyze-only', 'scrape-only']), default='full', 
              help='Tipo di workflow da eseguire: full (default), analyze-only (solo analisi), scrape-only (solo scraping)')
@click.option('-c', '--config', type=str, default='default', 
              help='Nome del file di configurazione da utilizzare')
def enterprise(ente_arg: str, ente_opt: str, workflow: str, config: str):
    """
    Esegue il workflow enterprise per un ente specifico.
    Questo comando coordina tutti i servizi per l'analisi completa.
    """
    ente = ente_opt or ente_arg
    if not ente:
        raise click.UsageError("Specificare l'ente come argomento posizionale o tramite --ente (es. `python run.py enterprise sperone`).")

    from delibere_comunali.core.orchestrator import CentralOrchestrator

    # Initialize orchestrator with the target entity
    orchestrator = CentralOrchestrator(ente=ente)
    
    # Map workflow options to corresponding parameters
    workflow_mapping = {
        'full': 'full',
        'analyze-only': 'analyze_only',  # Run only analysis without scraping
        'scrape-only': 'scrape_only'  # Run only scraping without analysis
    }
    
    workflow_type = workflow_mapping.get(workflow, 'full')
    
    custom_params = {}
    if workflow == 'scrape-only':
        # For scraping only, we might want to skip other analyses
        custom_params = {'skip_risk': True, 'skip_kpi': True, 'skip_ml': True, 'skip_audit': True}
    elif workflow == 'analyze-only':
        # For analysis only, we want to run analysis but not scraping
        custom_params = {'skip_scraping': True}
    
    results = orchestrator.run_workflow(
        workflow_type=workflow_type,
        ente=ente,
        custom_params=custom_params
    )
    
    click.echo(f"Enterprise workflow completed for {ente}")
    return results


@cli.command()
@click.option('--base', default='data/baiano/albo_download', help='Cartella base dei dati.')
@click.option('--ente', default=None, help='Identificativo ente (opzionale)')
@click.option('--use-llm', is_flag=True, help='Abilita arricchimento LLM (opzionale)')
@click.option('--llm-provider', default=None, help='Provider LLM (openai, gemini, mistral...)')
@click.option('--llm-model', default=None, help='Modello LLM da usare')
def audit(base: str, ente: str, use_llm: bool, llm_provider: str, llm_model: str):
    """
    Esegue l'audit antifrode sugli atti comunali.
    """
    original_argv = sys.argv
    try:
        from delibere_comunali.processing.audit_engine import main as audit_main

        # Simula gli argomenti a riga di comando per il modulo target
        sys.argv = ['audit_engine.py', '--base', base]
        if ente:
            sys.argv.extend(['--ente', ente])
        if use_llm:
            sys.argv.append('--use-llm')
        if llm_provider:
            sys.argv.extend(['--llm-provider', llm_provider])
        if llm_model:
            sys.argv.extend(['--llm-model', llm_model])

        audit_main()
    except ImportError:
        print("❌ Modulo di audit non trovato. Assicurati che le dipendenze siano installate.")
    except Exception as e:
        print(f"❌ Errore durante l'esecuzione dell'audit: {e}", file=sys.stderr)
    finally:
        sys.argv = original_argv


@cli.command()
@click.option('--base', default=None, help='Cartella base dei dati.')
@click.option('--ente', default=None, help='Identificativo ente (opzionale)')
def build_kg(base: str, ente: str):
    """
    Costruisce il knowledge graph relazionale.
    """
    original_argv = sys.argv
    try:
        from delibere_comunali.knowledge_graph.builder import main as builder_main

        # If base is not provided but ente is, construct the base path from ente
        if base is None and ente is not None:
            base = f"data/{ente}/albo_download"
        elif base is None:
            # Default to baiano if neither base nor ente is provided
            base = 'data/baiano/albo_download'

        # Simula gli argomenti a riga di comando
        sys.argv = ['builder.py', '--base', base]
        if ente:
            sys.argv.extend(['--ente', ente])

        builder_main()
    except ImportError:
        print("❌ Modulo builder del Knowledge Graph non trovato.")
    except Exception as e:
        print(f"❌ Errore durante la costruzione del Knowledge Graph: {e}", file=sys.stderr)
    finally:
        sys.argv = original_argv


@cli.command()
@click.option('--input', required=True, help='File CSV di input con documenti parsati.')
@click.option('--output', required=True, help='File CSV di output con classificazioni migliorate.')
def post_process_classification(input: str, output: str):
    """
    Applica post-elaborazione alle classificazioni dei documenti con OCR.
    """
    try:
        from delibere_comunali.parsing.post_process_classification import apply_post_processing_classification
        
        success = apply_post_processing_classification(Path(input), Path(output))
        if success:
            print('[OK] Post-processing della classificazione completato con successo.')
        else:
            print('❌ Errore nel post-processing della classificazione.')
    except ImportError:
        print("❌ Modulo di post-processing non trovato.")
    except Exception as e:
        print(f"❌ Errore durante il post-processing: {e}", file=sys.stderr)


@cli.command()
@click.option('--base', default='data/baiano/albo_download', help='Cartella base dei dati.')
@click.option('--ente', default=None, help='Identificativo ente (opzionale)')
def analyze_topology(base: str, ente: str):
    """
    Analizza la topologia del knowledge graph.
    """
    try:
        # Importa il nuovo modulo refactorizzato
        from delibere_comunali.analysis.topology_analyzer import main as analyze_topology_main
        from delibere_comunali.utils.config import get_tenant_dir

        effective_ente = ente or 'baiano'
        effective_base = base or str(get_tenant_dir(effective_ente) / "albo_download")

        analyze_topology_main(ente=effective_ente, base_dir=effective_base)
    except Exception as e:
        print(f"❌ Errore durante l'analisi topologica: {e}", file=sys.stderr)
        sys.exit(1)


@cli.command()
@click.option('--ente', required=True, help='Nome dell\'ente per cui addestrare il modello.')
def train_classifier(ente: str):
    """
    Addestra il modello di classificazione con ottimizzazione degli iperparametri.
    """
    try:
        from delibere_comunali.ml.classifier_trainer import train_and_evaluate_classifier
        from delibere_comunali.utils.config import get_tenant_dir

        print(f"Avvio training per l'ente: {ente}")
        base_path = get_tenant_dir(ente)
        # Assicurati che il percorso base per il training sia corretto
        training_base_path = base_path / "albo_download" if base_path.name != "albo_download" else base_path
        train_and_evaluate_classifier(training_base_path)
        print(f"✅ Training completato per l'ente: {ente}")
    except Exception as e:
        print(f"❌ Errore durante il training del classificatore: {e}", file=sys.stderr)


@cli.command()
@click.option('--base', default='data/baiano/albo_download', help='Cartella base dei dati.')
@click.option('--ente', default=None, help='Identificativo ente (opzionale)')
def supervised_training(base: str, ente: str):
    """
    Esegue il riaddestramento supervisionato con feedback umano.
    """
    original_argv = sys.argv
    try:
        from delibere_comunali.ml.trainer import main as trainer_main

        # Simula gli argomenti a riga di comando
        sys.argv = ['trainer.py', '--base', base]
        if ente:
            sys.argv.extend(['--ente', ente])

        trainer_main()
    except ImportError:
        print("❌ Modulo di training non trovato.")
    except Exception as e:
        print(f"❌ Errore durante il training supervisionato: {e}", file=sys.stderr)
    finally:
        sys.argv = original_argv


@cli.command()
def metrics_exporter():
    """
    Avvia il server per l'esportazione delle metriche e il monitoraggio.
    """
    from delibere_comunali.web.metrics_exporter import main as exporter_main
    print("Avvio del server di esportazione metriche...")
    exporter_main()


@cli.command()
@click.option('--user-identifier', required=True, help='Identificativo utente da cancellare (CF, PIVA, email, etc.)')
@click.option('--data-path', default='data/', help='Percorso dei dati in cui cercare i dati utente')
def gdpr_delete(user_identifier: str, data_path: str):
    """
    Implementa il diritto all'oblio (GDPR Art. 17) cancellando i dati utente.
    """
    if get_privacy_guard is None:
        print("❌ Modulo privacy guard non disponibile: dipendenze mancanti")
        return
        
    try:
        privacy_guard = get_privacy_guard()
        success = privacy_guard.right_to_be_forgotten(user_identifier, Path(data_path))
        
        if success:
            print(f"✅ Diritto all'oblio eseguito per l'utente: {user_identifier}")
        else:
            print(f"❌ Errore nell'esecuzione del diritto all'oblio per l'utente: {user_identifier}")
            
    except Exception as e:
        print(f"❌ Errore nell'esecuzione del diritto all'oblio: {e}")


@cli.command()
@click.option('--ente', required=True, help='Nome dell\'ente per cui generare il report di conformità')
def privacy_report(ente: str):
    """
    Genera un report di conformità GDPR per un ente specifico.
    """
    if get_privacy_guard is None:
        print("❌ Modulo privacy guard non disponibile: dipendenze mancanti")
        return
        
    try:
        privacy_guard = get_privacy_guard()
        report = privacy_guard.generate_privacy_report([ente])
        
        print(f"📊 Report di conformità GDPR per l'ente: {ente}")
        print(f"   Punteggio di conformità: {report['gdpr_compliance_score']}/100")
        print(f"   Campi sensibili rilevati: {len(report['sensitive_fields_detected'])}")
        print(f"   Raccomandazioni: {len(report['recommendations'])}")
        
        # Salva il report
        report_path = Path(f"data/{ente}/reports/privacy_compliance.json")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        
        import json
        with open(report_path, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        
        print(f"📋 Report salvato in: {report_path}")
        
    except Exception as e:
        print(f"❌ Errore nella generazione del report di conformità: {e}")


@cli.command()
def control_room():
    """
    Avvia la dashboard di controllo (Streamlit app).
    """
    # Esegue l'app Streamlit della control room
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        "src/delibere_comunali/cli/app_control_room.py",
        "--server.port",
        "8501",
        "--server.address",
        "0.0.0.0"
    ]
    
    result = subprocess.run(cmd, cwd=os.getcwd())
    return result.returncode


@cli.command()
def dashboard():
    """
    Alias per avviare la dashboard di controllo (Streamlit app).
    """
    # Chiama lo stesso comando della control room
    control_room()


@cli.command()
def ui():
    """
    Alias per avviare l'interfaccia utente (Streamlit app).
    """
    # Chiama lo stesso comando della control room
    control_room()


# Legacy command mapping system for backward compatibility
PROJECT_ROOT = Path(__file__).resolve().parent

def _run_tool(script_candidates, module_candidates, args):
    """Esegue uno script o modulo con i parametri forniti."""
    # Controlla prima i moduli
    for module in module_candidates:
        try:
            cmd = [sys.executable, "-m", module] + list(sanitize_command_args(args))
            return run_subprocess_securely(cmd)
        except subprocess.CalledProcessError as e:
            print(f"❌ Errore nell'esecuzione del modulo {module}: {e}")
            return e.returncode
        except FileNotFoundError:
            continue  # Prova il successivo
    
    # Poi prova gli script
    for script in script_candidates:
        script_path = Path(script)
        if not script_path.is_absolute():
            script_path = PROJECT_ROOT / script
        if script_path.exists():
            cmd = [sys.executable, str(script_path)] + list(sanitize_command_args(args))
            try:
                return run_subprocess_securely(cmd)
            except subprocess.CalledProcessError as e:
                print(f"❌ Errore nell'esecuzione dello script {script_path}: {e}")
                return e.returncode
        else:
            continue
    
    print(f"❌ File non trovato: {script_candidates or module_candidates}")
    return 1


def _sanitize_input(input_str):
    """Sanitize input to prevent command injection."""
    if not isinstance(input_str, str):
        return input_str
    # Remove potentially dangerous characters
    return input_str.replace(';', '').replace('|', '').replace('&', '').replace('`', '').replace('$(', '').replace('\n', '').replace('\r', '')


def _handle_alias_command(cmd, args):
    """Handle command aliases by redirecting to the appropriate command."""
    alias_map = {
        "control-room": "dashboard",
        "ui": "dashboard",
        "dashboard": "streamlit_dashboard"
    }
    
    if cmd in alias_map:
        target_cmd = alias_map[cmd]
        if target_cmd == "streamlit_dashboard":
            # Special handling for streamlit apps
            cmd = [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                "src/delibere_comunali/cli/app_control_room.py",
                "--server.port",
                "8501",
                "--server.address",
                "0.0.0.0"
            ] + list(sanitize_command_args(args))
            return run_subprocess_securely(cmd, cwd=os.getcwd())
    return None


# Mapping dei comandi legacy
COMMAND_MAP = {
    # Comandi principali
    "scrape": ("-m", "delibere_comunali.scraping.new_albo_scraper"),
    "analyze": ("-m", "delibere_comunali.parsing.analyze_albo"),
    "pipeline": ("-m", "delibere_comunali.cli.run_pipeline"),
    "validate-csv": ("-m", "delibere_comunali.validation.csv_validator"),
    "validate-output": ("-m", "delibere_comunali.validation.output_validator"),  # Updated to new module
    
    # Comandi enterprise
    "orchestrate": ("-m", "delibere_comunali.core.orchestrator"),
    "data-coord": ("-m", "delibere_comunali.core.data_coordinator"),
    "enterprise": ("-m", "delibere_comunali.core.enterprise_orchestration"),
    "config-mgmt": ("-m", "delibere_comunali.core.config_manager"),
    
    # Comandi ML e analytics
    "risk-assessment": ("-m", "delibere_comunali.analysis.risk_assessment"),
    "management-kpi": ("-m", "delibere_comunali.analysis.management_kpi"),
    "actuarial-analysis": ("-m", "delibere_comunali.analysis.actuarial_analysis"),
    
    # Comandi di post-processing e correzioni
    "post-process-classification": ("-m", "delibere_comunali.parsing.post_process_classification"),
    "apply-corrections": ("-m", "delibere_comunali.processing.correction_handler"),
    
    # Dashboard e UI
    "dashboard": ("streamlit_dashboard",),  # Placeholder for special handling
    "rag": ("-m", "delibere_comunali.rag.rag_app"),
    "run-pipeline": ("-m", "delibere_comunali.cli.run_pipeline"),
    "scraper": ("-m", "delibere_comunali.scraping.new_albo_scraper"),
    
    # Script legacy in scripts/
    "build-kg": (str(PROJECT_ROOT / "scripts" / "build_knowledge_graph.py"),),
    "analyze-topology": (str(PROJECT_ROOT / "scripts" / "analyze_topology.py"),),
    "detect-anomalies": (str(PROJECT_ROOT / "scripts" / "detect_anomalies.py"),),
    "export-linkeddata": (str(PROJECT_ROOT / "scripts" / "export_linked_data.py"),),
    "train": (str(PROJECT_ROOT / "scripts" / "train_model.py"),),
    "clean-texts": (str(PROJECT_ROOT / "scripts" / "clean_texts.py"),),
    "sync-texts": (str(PROJECT_ROOT / "scripts" / "sync_texts.py"),),
    "generate-groundtruth": (str(PROJECT_ROOT / "scripts" / "generate_ground_truth.py"),),
    "visualize-graph": (str(PROJECT_ROOT / "scripts" / "visualizza_grafo.py"),),
    "explore": (str(PROJECT_ROOT / "scripts" / "explore_albo.py"),),
    "reconcile": (str(PROJECT_ROOT / "scripts" / "reconcile_semantic.py"),),
    "validate-fase0": (str(PROJECT_ROOT / "scripts" / "validate_fase0.py"),),
    "validate-ground": (str(PROJECT_ROOT / "scripts" / "validate_ground_truth.py"),),
    "verify-output": (str(PROJECT_ROOT / "scripts" / "verify_output.py"),),
    "update-preview": (str(PROJECT_ROOT / "scripts" / "update_preview.py"),),
    "finance-validate": (str(PROJECT_ROOT / "scripts" / "finance_validator.py"),),
    "random-forest": (str(PROJECT_ROOT / "scripts" / "randomForest.py"),),
}

# Comandi speciali che richiedono lancio con Streamlit
STREAMLIT_COMMANDS = {"rag", "apply-corrections", "risk-assessment", "actuarial-analysis", "management-kpi"}


def normalize_command(cmd):
    """Normalizza il comando convertendo underscore in trattini."""
    return cmd.lower().replace("_", "-")


def main():
    """Funzione principale per il sistema di comandi legacy."""
    if len(sys.argv) < 2:
        print("Usage: python run.py <command> [args...]")
        print("\nAvailable commands:")
        for cmd in sorted(COMMAND_MAP.keys()):
            print(f"  {cmd}")
        print("\nCore orchestration commands:")
        print("  orchestrate    Execute full coordination pipeline between all advanced modules (Risk Assessment, KPI, ML, Audit)")
        print("  data-coord     Interact with centralized data coordinator for shared data management")
        print("  enterprise     Execute enterprise orchestration with configurable parameters")
        print("  config-mgmt    Manage enterprise configuration settings")
        print("\nAdvanced analysis commands:")
        print("  risk-assessment     Execute risk assessment analysis")
        print("  actuarial-analysis  Execute actuarial analysis and provisioning")
        print("  management-kpi      Execute management KPI calculation")
        print("\nFor more information on orchestration commands, see COORDINATION_GUIDE.md")
        sys.exit(0)

    cmd = normalize_command(sys.argv[1])
    args = sys.argv[2:]

    # Handle aliases
    if cmd in ["control-room", "ui"]:
        # Special handling for control-room and ui aliases
        if cmd == "control-room" or cmd == "ui":
            cmd = "dashboard"  # Redirect to dashboard handling

    # Sanitize command to prevent command injection
    if not re.match(r'^[a-zA-Z0-9_-]+$', cmd):
        print(f"❌ Comando non valido: {cmd}")
        sys.exit(1)

    if cmd not in COMMAND_MAP:
        suggestions = [c for c in COMMAND_MAP.keys() if cmd in c or c in cmd]
        error_msg = f"❌ Comando sconosciuto: {sys.argv[1]}"
        if suggestions:
            error_msg += f"\nDid you mean: {', '.join(suggestions)}?"
        else:
            error_msg += f"\nComandi disponibili: {', '.join(sorted(COMMAND_MAP.keys()))}"
        print(error_msg)
        sys.exit(1)

    cmd_config = COMMAND_MAP[cmd]

    # Imposta PYTHONPATH in modo che `src/` sia sempre nel path (necessario per Streamlit e script legacy)
    env = os.environ.copy()
    src_path = str(PROJECT_ROOT / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    if src_path not in existing_pythonpath.split(os.pathsep):
        env["PYTHONPATH"] = src_path + (os.pathsep + existing_pythonpath if existing_pythonpath else "")

    # Special handling for dashboard
    if cmd == "dashboard":
        # Launch the Streamlit app directly
        full_cmd = [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            "src/delibere_comunali/cli/app_control_room.py",
            "--server.port",
            "8501",
            "--server.address",
            "0.0.0.0"
        ] + sanitize_command_args(args)
        return run_subprocess_securely(full_cmd)
    elif cmd in STREAMLIT_COMMANDS and cmd_config[0] == "-m":
        module_path = cmd_config[1].replace(".", "/")
        script_path = PROJECT_ROOT / "src" / f"{module_path}.py"
        full_cmd = [sys.executable, "-m", "streamlit", "run", str(script_path), "--"] + sanitize_command_args(args)
    elif cmd_config[0] == "-m":
        # Se il primo elemento è "-m", allora è un modulo
        full_cmd = [sys.executable, *cmd_config, *sanitize_command_args(args)]
    elif cmd_config[0] == "streamlit_dashboard":
        # Special case for dashboard
        full_cmd = [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            "src/delibere_comunali/cli/app_control_room.py",
            "--server.port",
            "8501",
            "--server.address",
            "0.0.0.0"
        ] + sanitize_command_args(args)
    else:
        # Altrimenti è uno script
        full_cmd = [sys.executable, *cmd_config, *sanitize_command_args(args)]

    try:
        exit_code = run_subprocess_securely(full_cmd, env=env)
        sys.exit(exit_code)
    except Exception as e:
        print(f"❌ Errore critico durante l'esecuzione: {e}")
        sys.exit(1)


@cli.command(name="ingest-l0")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--mapping", default="mappatura_comuni_integrata.csv", help="CSV anagrafica comuni.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
@click.option("--limit", default=None, type=int, help="Numero massimo di comuni da processare.")
@click.option("--max-concurrency", default=50, type=int, help="Comuni in parallelo.")
@click.option("--delay-per-domain", default=1.0, type=float, help="Delay (s) per singolo dominio.")
@click.option("--max-pages", default=1, type=int, help="Numero massimo di pagine lista da seguire per comune.")
@click.option("--include-storico", is_flag=True, default=False, help="Include anche l'archivio storico Halleyweb (sto=1 / delibere / bandi-di-gara) per raccogliere più atti per ente.")
@click.option("--date-from", default=None, help="Data inizio backfill storico (YYYY-MM-DD, es. 2024-01-01).")
@click.option("--date-to", default=None, help="Data fine backfill storico (YYYY-MM-DD, es. 2024-12-31).")
def ingest_l0(db: str, mapping: str, provincia: str, regione: str, limit: int, max_concurrency: int, delay_per_domain: float, max_pages: int, include_storico: bool, date_from: str, date_to: str):
    """
    Ingestion territoriale v2 Livello 0: raccoglie in parallelo solo i metadati
    e applica il Triage (L0_SKIP / L1_NATIVE / L2_PRIORITY) senza scaricare PDF.
    """
    from delibere_comunali.ingestion import ComuneTarget, Level0Harvester, TerritorialStore

    store = TerritorialStore(db_path=db)
    mapping_path = Path(mapping)
    if mapping_path.exists():
        loaded = store.upsert_comuni_from_csv(mapping_path)
        click.echo(f"Anagrafica caricata: {loaded} comuni.")

    rows = store.get_comuni_targets(
        provincia=provincia, regione=regione, only_with_url=True, limit=limit
    )
    targets = [ComuneTarget.from_row(r) for r in rows]
    if not targets:
        click.echo("Nessun comune con URL albo mappato per il filtro selezionato.")
        return

    scope = f"prov={provincia or '*'},reg={regione or '*'}"
    harvester = Level0Harvester(
        store=store,
        max_concurrency=max_concurrency,
        delay_per_domain=delay_per_domain,
        max_pages=max_pages,
        include_storico=include_storico,
        date_from=date_from,
        date_to=date_to,
    )
    res = asyncio.run(harvester.harvest_targets(targets, scope=scope))
    click.echo(
        f"Run {res.run_id} completato in {res.duration_sec}s | "
        f"Comuni OK: {res.comuni_ok}/{res.comuni_total} | "
        f"Atti visti: {res.atti_seen} (nuovi: {res.atti_new}) | "
        f"Coda L1: {res.atti_l1_queued}, L2 priorità: {res.atti_l2_queued}"
    )


@cli.command(name="territorial-status")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
def territorial_status(db: str, provincia: str, regione: str):
    """
    Mostra i KPI territoriali aggregati dallo store v2 (copertura comuni, atti, riduzione PDF).
    """
    import json
    from delibere_comunali.ingestion import TerritorialStore

    store = TerritorialStore(db_path=db)
    summary = store.get_territorial_summary(provincia=provincia, regione=regione)
    click.echo(json.dumps(summary, indent=2, ensure_ascii=False))


@cli.command(name="ingest-l1")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--limit", default=100, type=int, help="Numero massimo di atti da processare.")
@click.option("--max-concurrency", default=20, type=int, help="Download PDF in parallelo.")
@click.option("--delay-per-domain", default=1.0, type=float, help="Delay (s) per singolo dominio.")
@click.option("--min-triage", default=1, type=int, help="Livello minimo di triage (1=L1, 2=solo L2).")
@click.option("--requeue-stubs", is_flag=True, default=False, help="Rimette in coda L1 gli atti precedentemente marcati invalid_html_stub.")
def ingest_l1(db: str, provincia: str, limit: int, max_concurrency: int, delay_per_domain: float, min_triage: int, requeue_stubs: bool):
    """
    Ingestion territoriale v2 Livello 1: scarica selettivamente i PDF in coda (L1/L2),
    estrae testo nativo e entità, e accoda a L2 OCR solo gli atti scansionati ad alta priorità.
    """
    from delibere_comunali.ingestion import Level1Worker, TerritorialStore

    store = TerritorialStore(db_path=db)
    if requeue_stubs:
        requeued = store.requeue_invalid_html_stubs(provincia=provincia)
        click.echo(f"Rimessi in coda L1 {requeued} atti `invalid_html_stub`.")
    worker = Level1Worker(
        store=store,
        max_concurrency=max_concurrency,
        delay_per_domain=delay_per_domain,
    )
    res = asyncio.run(
        worker.process_queue(provincia=provincia, limit=limit, min_triage_level=min_triage)
    )
    click.echo(
        f"Livello 1 completato in {res.duration_sec}s | "
        f"Processati: {res.processed} | Parsati L1: {res.parsed_l1} (dedup: {res.dedup_hits}) | "
        f"Escalati L2 OCR: {res.escalated_l2_ocr} | Scan bassa prio saltati: {res.skipped_low_prio_scan} | "
        f"Errori: {res.failed}"
    )


@cli.command(name="territorial-audit")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
@click.option("--threshold", default=40000.0, type=float, help="Soglia sotto-soglia territoriale (€).")
@click.option("--out", default=None, help="File JSON di output opzionale (include grafo federato).")
def territorial_audit(db: str, provincia: str, regione: str, threshold: float, out: str):
    """
    Esegue l'audit cross-ente per il Regolatore (concentrazione fornitori, smurfing
    territoriale, anomalie IBAN/CIG) e costruisce il Knowledge Graph federato.
    """
    import json
    from delibere_comunali.ingestion import (
        TerritorialStore,
        build_federated_knowledge_graph,
        run_territorial_audit,
    )

    store = TerritorialStore(db_path=db)
    report = run_territorial_audit(
        store,
        provincia=provincia,
        regione=regione,
        sotto_soglia_threshold=threshold,
    )
    graph = build_federated_knowledge_graph(store, provincia=provincia, regione=regione)
    payload = {**report, "federated_graph_stats": graph["stats"]}

    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps({**report, "federated_graph": graph}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        click.echo(f"Report territoriale salvato in: {out_path}")
    else:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))


@cli.command(name="territorial-search")
@click.argument("query", type=str)
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
@click.option("--section", default=None, help="Filtra per sezione logica (es. DISPOSITIVO, VISTO_CONTABILE).")
@click.option("--limit", default=10, type=int, help="Numero massimo di citazioni.")
def territorial_search(query: str, db: str, provincia: str, regione: str, section: str, limit: int):
    """
    Ricerca ibrida territoriale (SQLite FTS5 BM25 + RRF) su atti indicizzati per sezioni,
    con citazioni strutturate e auditabili (Comune, Atto, CIG, P.IVA, Importo, Estratto).
    """
    import json
    from delibere_comunali.ingestion import TerritorialStore
    from delibere_comunali.rag.territorial_rag import TerritorialHybridRAG

    store = TerritorialStore(db_path=db)
    rag = TerritorialHybridRAG(store=store)
    hits = rag.search(
        query=query,
        provincia=provincia,
        regione=regione,
        section_type=section,
        limit=limit,
    )
    click.echo(json.dumps(hits, indent=2, ensure_ascii=False))


@cli.command(name="ingest-l2")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
@click.option("--limit", default=50, type=int, help="Numero massimo di atti scansionati L2 da processare.")
@click.option("--max-concurrency", default=4, type=int, help="Worker OCR paralleli.")
@click.option("--dpi", default=180, type=int, help="Risoluzione rendering PDF per OCR (default 180 DPI).")
@click.option("--max-pages", default=4, type=int, help="Pagine mirate per atto (prime + ultime).")
def ingest_l2(db: str, provincia: str, regione: str, limit: int, max_concurrency: int, dpi: int, max_pages: int):
    """
    Ingestion territoriale v2 Livello 2: esegue OCR mirato (180 DPI, prime/ultime pagine)
    solo sulla coda `queued_l2_ocr` ad alta priorità e indicizza il testo in FTS5.
    """
    from delibere_comunali.ingestion import Level2OCRWorker, TerritorialStore

    store = TerritorialStore(db_path=db)
    worker = Level2OCRWorker(
        store=store,
        max_concurrency=max_concurrency,
        dpi=dpi,
        max_pages=max_pages,
    )
    res = asyncio.run(
        worker.process_queue(provincia=provincia, regione=regione, limit=limit)
    )
    click.echo(
        f"Livello 2 OCR completato in {res.duration_sec}s | "
        f"Processati: {res.processed} | Parsati L2: {res.parsed_l2} (dedup: {res.dedup_hits}) | "
        f"Chunk FTS5: {res.fts_chunks_indexed} | OCR vuoti: {res.empty_ocr} | Errori: {res.failed}"
    )


@cli.command(name="import-local-data")
@click.option("--data-dir", default="data", help="Cartella locale contenente le sottocartelle degli enti (es. data/).")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale di destinazione.")
@click.option("--mapping", default="mappatura_comuni_integrata.csv", help="CSV anagrafica nazionale comuni.")
@click.option("--no-fts", is_flag=True, help="Salta l'indicizzazione FTS5 per import ultra-rapido.")
@click.option("--max-texts", default=None, type=int, help="Limite opzionale di file .txt per singolo ente.")
def import_local_data(data_dir: str, db: str, mapping: str, no_fts: bool, max_texts: int):
    """
    Importa tutte le cartelle `data/<comune>/albo_download/` già presenti in locale
    nello store territoriale v2 (`data/territorial.db`) con estrazione P.IVA/CF/IBAN/CIG e FTS5.
    """
    import json
    from delibere_comunali.ingestion import TerritorialStore, import_local_data_dir

    store = TerritorialStore(db_path=db)
    rep = import_local_data_dir(
        store=store,
        data_dir=data_dir,
        mapping_csv=mapping,
        index_fts=not no_fts,
        max_texts_per_ente=max_texts,
    )
    click.echo(
        f"Import locale completato in {rep.duration_sec}s | "
        f"Enti importati: {rep.enti_imported}/{rep.enti_found} | "
        f"Metadati: {rep.metadati_rows} | Testi estratti: {rep.texts_extracted} | "
        f"Chunk FTS5: {rep.fts_chunks_indexed}"
    )
    if rep.per_ente:
        click.echo(json.dumps(rep.per_ente, indent=2, ensure_ascii=False))


@cli.command(name="discover-portals")
@click.option("--mapping", default="mappatura_comuni_integrata.csv", help="CSV anagrafica comuni da aggiornare.")
@click.option("--db", default="data/territorial.db", help="DB territoriale SQLite da sincronizzare.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
@click.option("--limit", default=None, type=int, help="Numero max di comuni non mappati da sondare.")
@click.option("--max-concurrency", default=15, type=int, help="Richieste di probing in parallelo.")
@click.option("--dry-run", is_flag=True, help="Non scrive modifiche su CSV/DB.")
def discover_portals(
    mapping: str,
    db: str,
    provincia: str,
    regione: str,
    limit: int,
    max_concurrency: int,
    dry_run: bool,
):
    """
    Auto-discovery asincrono dei portali Albo Pretorio (Halleyweb, OpenWeb, homepage)
    per censire automaticamente i Comuni non ancora mappati.
    """
    from delibere_comunali.ingestion import PortalDiscoveryEngine, TerritorialStore

    store = None if dry_run else TerritorialStore(db_path=db)
    engine = PortalDiscoveryEngine(max_concurrency=max_concurrency)
    rep = asyncio.run(
        engine.discover_from_csv(
            mapping_csv=mapping,
            provincia=provincia,
            regione=regione,
            limit=limit,
            update_csv=not dry_run,
            store=store,
        )
    )
    click.echo(
        f"Discovery completato in {rep.duration_sec}s | "
        f"Già mappati: {rep.already_mapped} | Sondati: {rep.checked} | "
        f"Nuovi portali trovati: {rep.discovered}"
    )
    for p in rep.found:
        click.echo(f"  + {p.codice_istat} {p.nome_comune} ({p.provincia}) -> [{p.scraper_adapter}] {p.url_albo_pretorio}")


@cli.command(name="import-anac")
@click.option("--source", required=True, help="File locale (.csv/.zip/.json/.jsonl), cartella o URL ANAC BDNCP.")
@click.option("--db", default="data/territorial.db", help="Percorso DB SQLite territoriale.")
@click.option("--mapping", default="mappatura_comuni_integrata.csv", help="CSV anagrafica comuni.")
@click.option("--provincia", default=None, help="Filtra per sigla provincia (es. AV).")
@click.option("--regione", default=None, help="Filtra per regione (es. Campania).")
@click.option("--year-from", default=None, type=int, help="Anno iniziale serie storica (es. 2021).")
@click.option("--year-to", default=None, type=int, help="Anno finale serie storica (es. 2026).")
def import_anac(
    source: str,
    db: str,
    mapping: str,
    provincia: str,
    regione: str,
    year_from: int,
    year_to: int,
):
    """
    Importa serie storiche pluriennali ANAC Open Data / BDNCP (CSV, ZIP, JSON/JSONL o URL)
    nello store territoriale v2, fondendole con gli atti dell'Albo Pretorio.
    """
    from delibere_comunali.ingestion import TerritorialStore, import_anac_dataset

    store = TerritorialStore(db_path=db)
    res = import_anac_dataset(
        store=store,
        source=source,
        mapping_csv=mapping,
        provincia=provincia,
        regione=regione,
        year_from=year_from,
        year_to=year_to,
    )
    click.echo(
        f"Import ANAC completato in {res.duration_sec}s | "
        f"Righe lette: {res.rows_read} | Match Comuni: {res.rows_matched} ({res.comuni_matched} enti) | "
        f"Importati: {res.rows_imported} | Anni: {res.years_covered}"
    )


if __name__ == "__main__":
    # Se viene eseguito direttamente con argomenti, usa il sistema legacy
    if len(sys.argv) > 1 and sys.argv[1] not in ['-h', '--help']:
        # Check if the command is one of the Click commands
        click_commands = ['enterprise', 'audit', 'build-kg', 'post-process-classification', 
                         'analyze-topology', 'supervised-training', 'metrics-exporter', 
                         'gdpr-delete', 'privacy-report', 'control-room', 'dashboard', 'ui',
                         'ingest-l0', 'ingest-l1', 'ingest-l2', 'import-local-data', 'import-anac',
                         'discover-portals',
                         'territorial-status', 'territorial-audit', 'territorial-search']
        if sys.argv[1] in click_commands:
            cli()
        else:
            main()
    else:
        # Per --help o nessun argomento, mostra l'aiuto del sistema Click
        cli()