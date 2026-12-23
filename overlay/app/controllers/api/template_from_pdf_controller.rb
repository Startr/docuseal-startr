# frozen_string_literal: true

# Startr's addition to DocuSeal (AGPL-3.0, like DocuSeal): POST /api/templates/pdf
# makes a template from a PDF, the way TemplatesUploadsController does for the web
# page. README.md, "A template from a PDF, by API", describes the call.
#
# It extends TemplatesController for one reason: template_params, so `submitters`
# and `fields` are the ones PUT /api/templates/:id accepts.
module Api
  class TemplateFromPdfController < TemplatesController
    skip_load_and_authorize_resource

    PDF_CONTENT_TYPE = Templates::CreateAttachments::PDF_CONTENT_TYPE
    MAX_PDF_SIZE = 20.megabytes
    # A 20 MB PDF is 28 MB of base64 with line breaks; the rest is room for fields.
    MAX_BODY_SIZE = 30.megabytes
    MAX_PREVIEW_HEIGHT = 17_000 # VIPS_MAX_COORD in DocuSeal's image
    MAX_TEXT_LENGTH = 255
    FINGERPRINT_KEY = 'template_from_pdf_sha256'

    KEYS = %w[file name folder_name external_id roles submitters fields].freeze
    ROUTE_KEYS = %w[controller action format].freeze
    URL_KEY_REGEXP = /ur[il]\z/i
    UUID_REGEXP = /\A\h{8}-\h{4}-\h{4}-\h{4}-\h{12}\z/
    # The template builder's types, without those it hides in the open-source
    # edition because they need a paid service: payment, phone, verification, kba.
    FIELD_TYPES = %w[text signature initials date datenow number image file select checkbox multiple radio cells stamp
                     heading strikethrough].freeze
    OPTION_TYPES = %w[select multiple radio].freeze

    InvalidParameterError = Params::BaseValidator::InvalidParameterError
    TooLargeError = Class.new(StandardError)
    ReferenceTakenError = Class.new(StandardError)

    rescue_from(TooLargeError) { |e| render json: { error: e.message }, status: :content_too_large }
    rescue_from(ReferenceTakenError) { |e| render json: { error: e.message }, status: :conflict }

    def create
      authorize!(:create, Template.new(account: current_account, author: current_user))

      validate_keys!

      @name = text_param(:name) || invalid!('name is required')
      @folder_name = text_param(:folder_name)
      @external_id = text_param(:external_id)
      @pdf = decode_pdf
      @fingerprint = build_fingerprint

      template = find_existing

      return render json: Templates::SerializeForApi.call(template) if template

      number_of_pages = validate_pdf!
      submitters = build_submitters
      fields = build_fields(submitters, number_of_pages)

      template, created = create_template(submitters, fields)

      render json: Templates::SerializeForApi.call(template), status: created ? :created : :ok
    end

    private

    # Runs before Rails parses the body, so an oversized one is never loaded.
    def process_action(*)
      return super if request.content_length.to_i <= MAX_BODY_SIZE

      render json: { error: too_large_message }, status: :content_too_large
    end

    def validate_keys!
      keys = params.keys - ROUTE_KEYS

      if (key = keys.grep(URL_KEY_REGEXP).first)
        invalid!("#{key} is not accepted: send the PDF itself, in base64, as file")
      end

      unknown_keys = keys - KEYS

      invalid!("Unknown parameters: #{unknown_keys.join(', ')}") if unknown_keys.present?
      invalid!('Send roles or submitters, not both') if params[:roles].present? && params[:submitters].present?
    end

    def text_param(key)
      value = params[key]

      return if value.nil?

      value = value.to_s if key == :external_id && value.is_a?(Integer)

      invalid!("#{key} must be a string") unless value.is_a?(String)
      invalid!("#{key} must not contain control characters") if value.match?(/[[:cntrl:]]/)
      invalid!("#{key} must be #{MAX_TEXT_LENGTH} characters at most") if value.length > MAX_TEXT_LENGTH

      value.strip.presence
    end

    def decode_pdf
      invalid!('file is required: a PDF, in base64') if params[:file].blank?
      invalid!('file must be a string: a PDF, in base64') unless params[:file].is_a?(String)

      data = Base64.strict_decode64(params[:file].delete(" \t\r\n"))

      raise TooLargeError, too_large_message if data.bytesize > MAX_PDF_SIZE

      invalid!('file is not a PDF') if Marcel::MimeType.for(StringIO.new(data)) != PDF_CONTENT_TYPE

      data
    rescue ArgumentError
      invalid!('file must be in base64')
    end

    # Opens the PDF with both libraries CreateAttachments uses, before anything is saved.
    def validate_pdf!
      # HexaPDF repairs a PDF cut short, which could lose pages without a word.
      invalid!('The PDF is broken: its end is missing') unless @pdf.byteslice([@pdf.bytesize - 2048, 0].max..)
                                                                   .include?('%%EOF')

      pdf = HexaPDF::Document.new(io: StringIO.new(@pdf))

      invalid!('The PDF is encrypted: send it without a password') if pdf.encrypted?

      number_of_pages = pdf.pages.count

      invalid!('The PDF has no pages') if number_of_pages.zero?

      validate_page_sizes!

      number_of_pages
    rescue HexaPDF::EncryptionError
      invalid!('The PDF is encrypted: send it without a password')
    rescue InvalidParameterError
      raise
    rescue StandardError
      invalid!('The PDF is broken: it cannot be read')
    end

    def validate_page_sizes!
      Pdfium::Document.open_bytes(@pdf) do |doc|
        doc.page_count.clamp(0, Templates::ProcessDocument::MAX_NUMBER_OF_PAGES_PROCESSED).times do |index|
          page = doc.get_page(index)

          if page.height / page.width * Templates::ProcessDocument::MAX_WIDTH > MAX_PREVIEW_HEIGHT
            invalid!("Page #{index + 1} is too long for its width")
          end
        end
      end
    end

    def build_submitters
      roles = params[:roles].presence
      submitters = list_param(:submitters)

      if roles
        invalid!('roles must be a list of names') unless roles.is_a?(Array) && roles.all? { |e| e.is_a?(String) }

        submitters = roles.map { |name| { 'name' => name } }
      end

      return Template.new.submitters.map(&:stringify_keys) if submitters.blank?

      submitters.each_with_index do |submitter, index|
        path = "submitters[#{index}]"

        invalid!("#{path}.name is required") if !submitter['name'].is_a?(String) || submitter['name'].blank?

        submitter['uuid'] = valid_uuid!(submitter['uuid'], "#{path}.uuid")
      end

      unique!(submitters.pluck('name'), 'Names in submitters')
      unique!(submitters.pluck('uuid'), 'uuid in submitters')

      submitters
    end

    # What template_params keeps of a list. A key it would drop is refused, not lost.
    def list_param(key)
      return [] if params[key].blank?

      invalid!("#{key} must be a list of objects") unless params[key].is_a?(Array)

      kept = template_params.to_h[key].as_json
      dropped = find_dropped(params.to_unsafe_h[key].as_json, kept, key.to_s)

      invalid!("#{dropped} is not accepted") if dropped

      kept
    end

    def find_dropped(sent, kept, path)
      case sent
      when Hash
        return path unless kept.is_a?(Hash)

        sent.each do |key, value|
          next if value.nil?

          dropped = kept.key?(key) ? find_dropped(value, kept[key], "#{path}.#{key}") : "#{path}.#{key}"

          return dropped if dropped
        end

        nil
      when Array
        return path if !kept.is_a?(Array) || kept.size != sent.size

        sent.each_with_index do |value, index|
          dropped = find_dropped(value, kept[index], "#{path}[#{index}]")

          return dropped if dropped
        end

        nil
      end
    end

    def build_fields(submitters, number_of_pages)
      fields = list_param(:fields)

      fields.each_with_index do |field, index|
        path = "fields[#{index}]"

        invalid!("#{path}.type must be one of #{FIELD_TYPES.join(', ')}") if FIELD_TYPES.exclude?(field['type'])
        invalid!("#{path}.name must be a string") unless field['name'].nil? || field['name'].is_a?(String)

        %w[required readonly].each do |key|
          invalid!("#{path}.#{key} must be true or false") unless field[key].in?([nil, true, false])
        end

        field['name'] ||= ''
        field['uuid'] = valid_uuid!(field['uuid'], "#{path}.uuid")
        field['submitter_uuid'] = find_submitter_uuid!(field, submitters, path)

        validate_options!(field, path)
        validate_areas!(field, number_of_pages, path)
      end

      unique!(fields.pluck('uuid'), 'uuid in fields')
      validate_conditions!(fields)

      fields
    end

    def find_submitter_uuid!(field, submitters, path)
      uuid = field['submitter_uuid']
      uuid ||= submitters.first['uuid'] if submitters.one?

      return uuid if submitters.any? { |submitter| submitter['uuid'] == uuid }

      invalid!("#{path}.submitter_uuid must be the uuid of one of the submitters")
    end

    def validate_options!(field, path)
      return if field['options'].nil? && OPTION_TYPES.exclude?(field['type'])

      invalid!("#{path}.options is required for #{field['type']}") if field['options'].blank?

      field['options'].each_with_index do |option, index|
        option['uuid'] = valid_uuid!(option['uuid'], "#{path}.options[#{index}].uuid")
      end

      unique!(field['options'].pluck('uuid'), "uuid in #{path}.options")
    end

    def validate_areas!(field, number_of_pages, path)
      field['areas'] ||= []

      field['areas'].each_with_index do |area, index|
        area_path = "#{path}.areas[#{index}]"

        unless area['page'].is_a?(Integer) && area['page'].between?(0, number_of_pages - 1)
          invalid!("#{area_path}.page must be 0 to #{number_of_pages - 1}")
        end

        unless area_on_page?(area)
          invalid!("#{area_path} must lie on the page: x, y, w and h are shares of its width and height, 0 to 1")
        end

        next if area['option_uuid'].nil?
        next if field['options'].to_a.any? { |option| option['uuid'] == area['option_uuid'] }

        invalid!("#{area_path}.option_uuid must be the uuid of one of the options")
      end
    end

    def area_on_page?(area)
      x, y, w, h, cell_w = area.values_at('x', 'y', 'w', 'h', 'cell_w')

      return false unless [x, y, w, h].all?(Numeric) && (cell_w.nil? || cell_w.is_a?(Numeric))

      x >= 0 && y >= 0 && w.positive? && h.positive? && x + w <= 1.0001 && y + h <= 1.0001
    end

    def validate_conditions!(fields)
      uuids = fields.pluck('uuid')

      fields.each_with_index do |field, index|
        next if field['conditions'].to_a.all? { |condition| uuids.include?(condition['field_uuid']) }

        invalid!("fields[#{index}].conditions must name the uuid of another field")
      end
    end

    # Of what was sent, not of the template, so it still matches after someone edits
    # the template in the web page. Without the name and the folder, which may change.
    def build_fingerprint
      content = params.to_unsafe_h.slice('roles', 'submitters', 'fields').compact_blank

      Digest::SHA256.hexdigest(sort_keys([@external_id, Digest::SHA256.hexdigest(@pdf), content]).to_json)
    end

    def sort_keys(value)
      case value
      when Hash then value.sort.to_h.transform_values { |e| sort_keys(e) }
      when Array then value.map { |e| sort_keys(e) }
      else value
      end
    end

    def find_existing
      return if @external_id.nil?

      template = Template.accessible_by(current_ability).order(:id).find_by(external_id: @external_id)

      return if template.nil?
      return template if template.preferences[FINGERPRINT_KEY] == @fingerprint

      raise ReferenceTakenError, "external_id is taken by template #{template.id}, made from another PDF or other " \
                                 'fields. That template is unchanged. Use a new external_id for a new version'
    end

    # The template stays archived, in the default folder and without its reference
    # until its pages are ready: nobody sees it half made.
    def create_template(submitters, fields)
      template = Template.new(account: current_account, author: current_user, name: @name, source: :api,
                              submitters:, fields:, archived_at: Time.current,
                              preferences: { FINGERPRINT_KEY => @fingerprint })

      Templates.maybe_assign_access(template)

      template.save!

      if (existing = attach_and_publish(template))
        return [existing, false]
      end

      WebhookUrls.enqueue_events(template, 'template.created')
      SearchEntries.enqueue_reindex(template)

      [template, true]
    end

    # Returns the template that already has the reference, if another request won.
    def attach_and_publish(template)
      attach_pdf(template)

      existing = publish_or_find_existing(template)
      published = existing.nil?

      existing
    ensure
      discard(template) unless published
    end

    # The same steps as TemplatesUploadsController#create.
    def attach_pdf(template)
      file = ActionDispatch::Http::UploadedFile.new(tempfile: StringIO.new(@pdf), type: PDF_CONTENT_TYPE,
                                                    filename: "#{@name.tr('/', '-')}.pdf")

      documents, = Templates::CreateAttachments.call(template, { files: [file] }, extract_fields: true)

      template.schema = documents.map { |doc| { 'attachment_uuid' => doc.uuid, 'name' => doc.filename.base } }

      if template.fields.blank?
        template.fields = Templates::ProcessDocument.normalize_attachment_fields(template, documents)

        template.schema.each { |item| item['pending_fields'] = true } if template.fields.present?
      else
        template.fields.each do |field|
          field['areas'].each { |area| area['attachment_uuid'] = documents.first.uuid }
        end
      end
    end

    # Locking the account makes one of two requests with the same reference wait,
    # then find the other's template. The lock is held for these few queries only.
    def publish_or_find_existing(template)
      Template.transaction do
        current_account.lock!

        existing = find_existing

        next existing if existing

        template.update!(folder: TemplateFolders.find_or_create_by_name(current_user, @folder_name),
                         external_id: @external_id, archived_at: nil)

        nil
      end
    end

    # Purges now: destroying the template alone leaves its files to a background job.
    def discard(template)
      template = Template.find(template.id)

      template.documents.each do |document|
        document.preview_images.each(&:purge)
        document.purge
      end

      template.reload.destroy!
    end

    def valid_uuid!(uuid, path)
      return SecureRandom.uuid if uuid.nil?
      return uuid if uuid.is_a?(String) && UUID_REGEXP.match?(uuid)

      invalid!("#{path} must be a UUID")
    end

    def unique!(values, label)
      invalid!("#{label} must be unique") if values.uniq.size != values.size
    end

    def invalid!(message)
      raise InvalidParameterError, message
    end

    def too_large_message
      "The PDF is too large: #{MAX_PDF_SIZE / 1.megabyte} MB at most"
    end
  end
end
