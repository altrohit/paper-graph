import sys

from src.cli import PaperExplorerCLI


def main_cli():
    if len(sys.argv) < 2:
        print("Usage: python main.py <paper_doi>")
        sys.exit(1)

    doi = sys.argv[1]
    cli = PaperExplorerCLI()
    cli.run(doi)


def main():
    from server import run_server
    run_server()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main_cli()
    else:
        main()
