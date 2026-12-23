# DocuSeal, Startr brand

The Startr-branded build of [DocuSeal](https://github.com/docusealco/docuseal), the open-source document signing service, as Startr LLC runs it at https://seal.startr.cloud.

It is DocuSeal 3.0.3, pinned by digest, plus a small overlay:

- Seven page templates show the Startr mark and name beside a "powered by DocuSeal" credit. The signing and start pages also link to this source.
- One stylesheet, `overlay/public/startr-theme.css`, sets Startr's colours and Nunito Sans.
- The favicons are Startr's.
- One new API call, `POST /api/templates/pdf`, makes a template from a PDF.

Every other file is DocuSeal's own.

## Licence

AGPL-3.0, like DocuSeal, with DocuSeal's section 7(b) term: keep the "powered by DocuSeal" credit on every interactive page. See `LICENSE`, `LICENSE_ADDITIONAL_TERMS` and `NOTICE`. The Startr name and mark are not licensed for your own deployments (`NOTICE`, under section 7(e)).

## Build and run locally

```bash
COPYFILE_DISABLE=1 tar --no-xattrs --exclude .DS_Store --exclude .git -cf /tmp/docuseal.tar .
docker build -t docuseal-startr:local - < /tmp/docuseal.tar
docker run --rm -p 127.0.0.1:38080:3000 -v docuseal-test:/data/docuseal docuseal-startr:local
```

Open http://localhost:38080, create an admin, upload a PDF, send it and open the signing link. `--no-xattrs` matters on macOS: without it, tar adds extended-attribute headers that break the build. `captain-definition` lets CapRover build the same Dockerfile from that tarball.

## A template from a PDF, by API

`POST /api/templates/pdf` does what an upload on the web page does. It uses the same API key as DocuSeal's other calls. Startr wrote it from DocuSeal's open-source code alone; it is not DocuSeal's paid API.

```http
POST /api/templates/pdf
X-Auth-Token: <API key>
Content-Type: application/json

{
  "name": "Garden studio agreement",
  "folder_name": "Agreements",
  "external_id": "agreement-7-v1",
  "file": "<the PDF, in base64>",
  "submitters": [{"name": "Client", "uuid": "5b0f0a52-6d0e-4a53-9f0b-3c1d5a2f7e11"}],
  "fields": [{
    "name": "Client signature", "type": "signature", "required": true,
    "submitter_uuid": "5b0f0a52-6d0e-4a53-9f0b-3c1d5a2f7e11",
    "areas": [{"page": 1, "x": 0.24, "y": 0.28, "w": 0.3, "h": 0.07}]
  }]
}
```

The reply is the template, as `GET /api/templates/:id` shows it: 201 when it is new, 200 when it already existed.

| Key | Meaning |
|---|---|
| `name` | Required |
| `file` | Required: a PDF in base64, 20 MB at most, not encrypted |
| `folder_name` | The folder, made if missing. `Parent / Child` makes a subfolder |
| `external_id` | Your reference, see below |
| `submitters` | Who signs, as in `PUT /api/templates/:id`. Give each a `uuid` when there are several, so fields can name them |
| `roles` | Only the names of who signs, in place of `submitters` |
| `fields` | As in `PUT /api/templates/:id`. `page` counts from 0. `x`, `y`, `w` and `h` are shares of the page, from its top left corner. `attachment_uuid` is filled in for you. A field is optional unless `required` is true |

Without `fields`, the PDF's own form fields are picked up and given to the first signer, as on the web page.

**The same reference gives the same template.** Send the same `external_id` with the same PDF, signers and fields, and the existing template comes back unchanged, even if someone has edited, renamed or archived it since. Two such requests at once make one template. With another PDF, other signers or other fields, the answer is 409 and nothing changes, whether or not anyone has signed: use a new reference for a new version. Send the same UUIDs when you repeat a request, since they are part of the fields. Without a reference, every request makes a template.

Refusals are JSON, `{"error": "..."}`: 401 for a missing or wrong key, 403 for a user without the right, 409 for a taken reference, 413 for a PDF over 20 MB and 422 for anything else. A key the call does not know is refused rather than dropped, and so is any address: the call never fetches a file. A refused or failed request leaves nothing behind. DocuSeal has no page limit, so this call has none.

Multipart uploads do not work here: DocuSeal reads every body under `/api` as JSON.

### Test it

```bash
docker run -d --name docuseal-test -p 127.0.0.1:38080:3000 -v docuseal-test:/data/docuseal docuseal-startr:local
python3 test/api_template_pdf.py docuseal-test http://127.0.0.1:38080 ~/docuseal-test-output
```

The test needs Python 3 and nothing else. It makes a user, signs a document to the end, tries every refusal and uploads a PDF on the web page. Run it on a throwaway container only.

## What the overlay changes

`overlay/` mirrors `/app` in the image.

| File | Change |
|---|---|
| `app/views/layouts/_head_tags.html.erb` | Title starts "Startr"; links `/startr-theme.css?v=1` |
| `app/views/shared/_logo.html.erb` | The Startr mark in place of DocuSeal's |
| `app/views/shared/_title.html.erb` | App header: "Startr · powered by DocuSeal" |
| `app/views/start_form/_docuseal_logo.html.erb` | "Startr", then "powered by DocuSeal · source" |
| `app/views/submit_form/_docuseal_logo.html.erb` | Signing page: the same |
| `app/views/submissions/_logo.html.erb` | Mark over "powered by DocuSeal" |
| `app/views/templates_share_link_qr/_logo.html.erb` | QR poster: mark, "Startr", credit |
| `public/favicon*`, `public/apple-*` (8 files) | Startr icons |

New files:

- `public/startr-theme.css`, `public/startr/` (the mark, the fonts and their licence) and `SOURCE.md`, which the image serves at `/startr/source.txt`.
- `app/controllers/api/template_from_pdf_controller.rb`: the API call above.
- `config/initializers/template_from_pdf.rb`: its route, added through the `:routes` hook at the end of DocuSeal's `config/routes.rb`.

DocuSeal's own "Powered by DocuSeal" footers are untouched.

## Upgrading DocuSeal

1. Put the new release's index digest on the `FROM` line: `docker buildx imagetools inspect docuseal/docuseal:<version>`.
2. Diff the seven views between the old and new tags, and carry our change onto any that moved.
3. Check that DocuSeal still uses daisyUI 3 and the `docuseal` theme. daisyUI 4 renames the colour variables `startr-theme.css` sets.
4. Bump `?v=` in `_head_tags.html.erb` after a theme or mark change, and update the tags in `SOURCE.md`.
5. Run `test/api_template_pdf.py` on the new image. The API call leans on these parts of DocuSeal, so look at them first if a test fails:
   - the `:routes` hook in `config/routes.rb`. Check too that DocuSeal has not added its own `POST /api/templates/pdf`
   - `template_params` in `Api::TemplatesController`, which decides the keys of `submitters` and `fields`
   - the steps of `TemplatesUploadsController#create`, which `attach_pdf` repeats
   - `Templates::CreateAttachments`, `Templates::ProcessDocument`, `Pdfium::Document` and HexaPDF, which read the PDF
   - the field types in `app/javascript/template_builder/field_type.vue`
6. Test on a copy of real data first: a new DocuSeal version migrates its database when it starts.

## Branches

`develop` is the working branch. `master` and tags such as `v3.0.3-startr.1` record what runs in production.
