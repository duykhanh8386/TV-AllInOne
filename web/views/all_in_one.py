from src.route_manager import router
from web.components.all_in_one import create_all_in_one_page
from web.components.drawer import create_drawer, nav_state


@router.register("/all-in-one", "Auto Pipeline (All-in-One)", local_only=True)
def all_in_one_page():
    create_drawer()
    nav_state.set_active_route("/all-in-one")
    create_all_in_one_page()
