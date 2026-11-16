function txwtf.core.is_int(n)
   local num_n = tonumber(n)
   if num_n == nil then
      return false
   end
   return num_n==math.floor(num_n)
end


function txwtf.core.is_index(value)
   -- Returns whether the value is an index, aka zero positive
   -- integer value.
   if not txwtf.core.is_int(value) then
      return false
   end
   
   local int_value = nil
   if type(value) == "number" then
      int_value = value
   else
      int_value = tonumber(value, 10)
   end

   if tostring(int_value) ~= tostring(value) then
      return false
   end
   
   if int_value < 0 then
      return false
   end

   return true
end
