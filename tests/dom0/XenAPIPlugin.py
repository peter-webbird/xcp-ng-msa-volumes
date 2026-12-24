import json
import sys


def dispatch(functions):
    print(functions[sys.argv[1]](None, json.loads(sys.argv[2])))
