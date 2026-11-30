# Grid carbon intensity by AWS Region

`grid_intensity.csv` gives the average carbon intensity of the electricity grid each AWS Region draws on, in grams of CO2 (or CO2e) per kWh. `fit` uses it, with each Region's list-price level, as a prior for the Region multipliers: Regions with little usage lean on it, and `predict` uses it for Regions with no usage of your own.

AWS does not publish which emission factors it uses for location-based figures, only that they are the latest available and reviewed yearly. These are public values for the grid of each Region's location: a US state, a Canadian province or an Australian state where the national average would mislead, otherwise the country.

Sources:
- [Ember](https://ember-energy.org/), yearly electricity data, CC BY 4.0, through [Our World in Data's energy dataset](https://github.com/owid/energy-data) (`carbon_intensity_elec`, 2024).
- [EIA State Electricity Profiles](https://www.eia.gov/electricity/state/), 2024 CO2 emission rates of generation, converted from lbs/MWh (public domain).
- [Environment and Climate Change Canada](https://www.canada.ca/en/environment-climate-change/services/climate-change/pricing-pollution-how-it-will-work/output-based-pricing-system/federal-greenhouse-gas-offset-system/emission-factors-reference-values.html), electricity consumption intensity by province, 2024.
- Australian National Greenhouse Accounts Factors 2025, scope 2 factor for New South Wales. Melbourne uses Australia's national value until Victoria's is sourced.

Update the values when new years are published; they only set the prior's centre, and the fit estimates how far your Regions sit from it.
