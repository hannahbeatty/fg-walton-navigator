Map overlays: put station plans, waypoints, planned tracks or survey boxes here
before (or during) a cruise. Each file becomes a layer on the Live Map that the
crew can switch on and off. Files are picked up while the app runs.

  .csv      one point per row. Needs latitude and longitude columns (lat / latitude,
            lon / long / longitude); an optional name column (name / station / stn / id).
            Other columns appear when you click the point.
            Coordinates: 25.5667 / -79.95, or 25 34.0 N / 79 57.0 W, or 25°34.0'N.
              Station,Lat,Lon,Type
              FS-01,25 34.0 N,80 05.0 W,CTD
              FS-02,25.5667,-79.95,CTD
  .gpx      waypoints, routes and tracks (export from a chartplotter or OpenCPN)
  .kml      points, lines and polygons (export from Google Earth)
  .geojson  anything in GeoJSON

The file name becomes the layer name (underscores show as spaces). Files that can't
be read are listed with the reason under "overlays" at http://<host>:7860/api/health.
This README is ignored.
