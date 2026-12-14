const OVERVIEW_LOCATIONS_ID = "overview-locations";
const LOCATIONS_ROWS_URL_ATTRIBUTE = "data-rows-url";

async function loadOverviewLocations() {
    const body = document.getElementById(OVERVIEW_LOCATIONS_ID);
    if (!body) {
        return;
    }
    const rowsUrl = body.getAttribute(LOCATIONS_ROWS_URL_ATTRIBUTE);
    if (!rowsUrl) {
        return;
    }
    const response = await fetch(rowsUrl);
    if (response.ok) {
        body.innerHTML = await response.text();
    }
}

document.addEventListener("DOMContentLoaded", loadOverviewLocations);
