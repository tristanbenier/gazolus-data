# gazolus-data

Public site of Gazolus, a personal app that finds the best fuel station nearby, in France.

- `app/`: built app, generated. Do not edit it here.
- `pipeline/`: builds the price history from the official daily files (standard library only).
  Run the tests with `python3 -m unittest discover -s pipeline`.
- `history` branch: the price history, rebuilt every day by the `History` workflow. It keeps no
  past versions. Do not edit it.

The `Deploy` workflow publishes `app/` and the history together:

- app: https://tristanbenier.github.io/gazolus-data/
- history: https://tristanbenier.github.io/gazolus-data/data/meta.json, then one file per shard
  (`data/44.json`: stations whose id, padded to 8 digits, starts with 44).

Price data: Ministère de l'Économie, prix des carburants en France, Licence Ouverte (Etalab).

Site: https://tristanbenier.github.io/gazolus-data/
