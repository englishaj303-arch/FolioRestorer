"""Vytiskne SHA-256 souboru requirements.txt.

Používají ho spouštěče (start.bat / start.sh) k rozpoznání, že se změnil seznam
knihoven a je třeba je doinstalovat. Počítá se v Pythonu, takže výsledek nezávisí
na lokalizaci Windows ani na dostupnosti sha256sum / certutil.
"""
import hashlib
from pathlib import Path

print(hashlib.sha256(Path(__file__).with_name("requirements.txt").read_bytes()).hexdigest())
