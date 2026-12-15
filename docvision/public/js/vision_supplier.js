// Scan Card for the Supplier list.
// Adds to the list settings that ERPNext / Frappe and other apps already set, instead of replacing them,
// so their indicators, fields and actions keep working. Wrapped in a function so the helper names stay local.
(function () {
    const doctype = "Supplier";
    if (!frappe.listview_settings[doctype]) {
        frappe.listview_settings[doctype] = {};
    }
    const settings = frappe.listview_settings[doctype];

    // This file can run more than once (list load and, for Contact, form load): add Scan Card only once.
    if (settings.onload && settings.onload._docvision_scan_card) {
        return;
    }

    const previous_onload = settings.onload;
    settings.onload = function (listview) {
        if (previous_onload) {
            previous_onload.apply(this, arguments);
        }
        listview.page.add_menu_item(__("Scan Card"), function () {
            uploadImage(listview);
        });
    };
    settings.onload._docvision_scan_card = true;

    function uploadImage(frm) {
        frappe.prompt({
            fieldname: "image",
            fieldtype: "Attach Image",
            label: "Upload Image",
            reqd: 1,
            options: "Image"
        }, function (data) {
            const imgData = data.image;
            callExtractTextApi(imgData);
        }, "Upload Image");
    }

    function callExtractTextApi(image_url) {
        frappe.call({
            method: "docvision.docvision.api.extract_supplier_from_image",
            args: {
                "file_id": image_url
            },
            callback: function (response) {
                if (response.message) {
                    let data = response.message;

                    if (typeof data === "string") {
                        data = JSON.parse(data);
                    }
                    frappe.new_doc(doctype);
                    setTimeout(() => {
                        window.cur_frm.set_value(data);
                    }, 500);
                } else {
                    frappe.msgprint(__("No data returned from API."));
                }
            }
        });
    }
})();
