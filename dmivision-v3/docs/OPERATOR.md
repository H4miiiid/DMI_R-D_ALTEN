# Calibration Manager operator guide

## 1. Setup

Select a monitor from the list and upload original PNG or JPEG images.
Detection accepts different image dimensions and draws the detections in
each original image's pixel coordinates. For calibration, use the native
dimensions listed under the upload control for the configured camera setup.
Three images showing different screens are a good starting point. Keep the
camera and monitor fixed between images.

For a new monitor, select **Register a new monitor**. Enter its name, select
**Mark display corners**, and click the screen perimeter in order. Save the
boundary before measuring. Use **Profile and display IDs** for custom IDs
or a second display. Use the same monitor name or ID with Avvia.

Use the frame selector to switch images and the zoom slider to inspect the
image. Open **Saved calibrations** to review results by monitor and date.
A configured legacy SENSE artifact is listed separately with its file
modification date and its connector status.

## 2. Measure

Click a numbered box or select the matching number from the current frame's
element list. Enter its
measured X and Y in millimetres using the configured physical reference.
Use **Refine image point** to edit the native coordinates or choose a manual
point on the image. Add each measurement as a **Calibration point** used in
the fit or an **Independent validation point** withheld from the fit.

Aim for eight calibration points and four validation points. Distribute them
across the display, use different physical locations, and keep validation
points within the fitted area. The minimum is four calibration points and
three independent validation points. Review, edit or remove measurements in
the reference-point list.

## 3. Validate

In one calibration image, mark four well-spread textured landmarks on the measured plane.
Choose landmarks that stay visible in every measurement image. Confirm the
setup and choose **Evaluate and save result**. Expand **Validation measurements**
for mean, median, RMSE and maximum error.

- **Calibration saved for Avvia** means the result passed the selected
  evaluation threshold and the existing 3 mm operational accuracy gate.
  Avvia still checks setup and alignment before using it.
- **Saved for evaluation only** means the result passed the selected threshold
  but exceeds the operational accuracy gate. Any existing operational
  calibration stays available.
- **Rejected** means the result failed validation. Correct the measurements
  and run the evaluation again.

The default evaluation limit is 5 mm. Expand **Accuracy settings** to adjust
it. The separate alignment-change threshold is controlled by the connector
configuration. To update a calibration, complete a new measurement and save
a new revision. View recent revisions under **Setup → Saved calibrations**.

## Review unfamiliar status icons

Run Avvia, then open **Unknown Icon Review** and use **Refresh** to see
unfamiliar status icon crops from completed observations. Select a crop and
check the monitor name. Enter a name and choose **Save to dataset**, or
choose **Dismiss** for an unwanted crop. The connector loads new approvals
on the next capture for that monitor. Recognition uses the usual template
matching and stability checks. Learned names appear in the existing result
JSON. Register unfamiliar monitors before labeling if the monitor will be
renamed later.
