"""Run the release dashboard on this computer only."""

import argparse


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="practice with in-memory sample data")
    parser.add_argument("--port", type=int, default=5008)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    import panel as pn

    from tools.release_admin.storage import AwsStore

    from .app import ReleaseDashboard
    from .controller import ReleaseController
    from .demo import demo_store

    pn.extension()
    controller = ReleaseController(demo_store() if args.demo else AwsStore())

    def session():
        dashboard = ReleaseDashboard(controller, demo=args.demo)
        template = dashboard.view()
        pn.state.onload(dashboard.refresh)
        return template

    pn.serve(
        session,
        address="127.0.0.1",
        port=args.port,
        websocket_origin=[f"localhost:{args.port}", f"127.0.0.1:{args.port}"],
        show=not args.no_browser,
        title="RFC Release Manager",
    )


if __name__ == "__main__":
    main()
