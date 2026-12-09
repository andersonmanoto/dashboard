import sys
from pathlib import Path

# O pacote portal_sync/portal_sync fica antes do diretório portal_sync/
# (namespace) no sys.path, para o pytest rodar tanto da raiz do repo quanto
# de dentro de portal_sync/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
