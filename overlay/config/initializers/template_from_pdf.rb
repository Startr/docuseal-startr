# frozen_string_literal: true

# Startr's addition: POST /api/templates/pdf (app/controllers/api/template_from_pdf_controller.rb).
# DocuSeal runs the :routes hook at the end of config/routes.rb, so that file stays its own.
ActiveSupport.on_load(:routes) do
  namespace :api, defaults: { format: :json } do
    post 'templates/pdf', to: 'template_from_pdf#create', as: :template_from_pdf
  end
end
