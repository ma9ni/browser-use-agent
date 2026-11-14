#!/usr/bin/env python3
"""
Point d'entrée direct pour le scrappeur Playwright Free-Work (0$ de coût LLM).
Délègue l'exécution à la sous-commande 'freework' de main.py.
"""

import sys
from main import main

if __name__ == "__main__":
    sys.argv.insert(1, "freework")
    main()
